"""AI-friendly Typer CLI for 信安竞赛·长城杯 (ccb.xctf.org.cn)."""

from __future__ import annotations

import json
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path
from typing import Any, Callable, Optional

import typer
from rich.console import Console
from rich.table import Table

from . import __version__
from .ccb_client import AuthRequiredError, CcbError, SceneBusyError
from .config import AppConfig
from .recon import sanitize_text
from .service import CcbService


app = typer.Typer(
    name="ccb",
    help="信安竞赛·长城杯 (ccb.xctf.org.cn) AI 友好纯 CLI 与多线程协同刷题工具（默认 JSON 输出，支持第 5 条推理日志自动归档导出）",
    no_args_is_help=True,
)
auth_app = typer.Typer(help="管理 ccb.xctf.org.cn 浏览器会话凭据（不绕过验证码，由选手本人登录后导入）")
race_app = typer.Typer(help="发现、切换赛项并同步官方赛事公告")
env_app = typer.Typer(help="管理动态靶机（启动 / 状态 / 延时 / 销毁，支持多子代理保护锁）")
hub_app = typer.Typer(help="局域网多机多 Agent 协同模式（连接队长主机防撞题、共享靶机锁、汇聚第 5 条推理日志）")
kit_app = typer.Typer(help="内置零依赖 CTF 秒杀工具箱（多层编码剥洋葱 / 10合1 RSA 攻击 / 跨平台 strings+密码常量识别+尾藏ZIP提取 / 一键配环境）")

app.add_typer(auth_app, name="auth")
app.add_typer(race_app, name="race")
app.add_typer(env_app, name="env")
app.add_typer(hub_app, name="hub")
app.add_typer(kit_app, name="kit")

console = Console()


def _get_service() -> CcbService:
    return CcbService(AppConfig.load())


def _resolve_worker(worker: str) -> str:
    w = (worker or "").strip()
    if not w or w.lower() == "auto":
        return f"agent-{uuid.uuid4().hex[:6]}"
    return w


def _emit(
    command: str,
    data: Any,
    *,
    ok: bool = True,
    human: bool = False,
    human_render: Callable[[Any], None] | None = None,
) -> None:
    clean = sanitize_text(data)
    if human and human_render is not None:
        human_render(clean)
        return
    print(json.dumps({"ok": ok, "command": command, "data": clean}, ensure_ascii=False, indent=2))


def _handle_error(command: str, exc: Exception, human: bool) -> None:
    err_type = type(exc).__name__
    payload: dict[str, Any] = sanitize_text(
        {"ok": False, "command": command, "error_type": err_type, "error": str(exc)}
    )
    if isinstance(exc, SceneBusyError) and exc.active_scene:
        payload["active_scene"] = sanitize_text(exc.active_scene)
    if human:
        console.print(f"[bold red]{err_type}:[/bold red] {payload['error']}")
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    raise typer.Exit(code=2 if isinstance(exc, AuthRequiredError) else 1)


# ---- auth ----


@auth_app.command("status")
def auth_status_cmd(human: bool = typer.Option(False, "--human", "-H", help="人类可读输出")) -> None:
    """检查当前登录凭据是否有效。"""
    svc = _get_service()
    try:
        res = svc.auth_status()
        _emit(
            "auth status",
            res,
            ok=bool(res.get("authenticated")),
            human=human,
            human_render=lambda d: console.print(
                f"[green]已认证[/green] 用户: {d.get('username') or '-'} ({d.get('message')})"
                if d.get("authenticated")
                else f"[red]未认证[/red]: {d.get('message')}"
            ),
        )
    except Exception as exc:
        _handle_error("auth status", exc, human)
    finally:
        svc.close()


@auth_app.command("import")
def auth_import_cmd(
    credential: str = typer.Argument(..., help="从浏览器复制的 document.cookie 或 cr_jwttoken JWT"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """导入选手本人在浏览器登录后获取的 Cookie / JWT 凭据并校验。"""
    svc = _get_service()
    try:
        res = svc.auth_import(credential)
        _emit(
            "auth import",
            res,
            ok=bool(res.get("authenticated")),
            human=human,
            human_render=lambda d: console.print(
                f"[green]凭据导入成功[/green] 用户: {d.get('username') or '-'}"
                if d.get("authenticated")
                else f"[yellow]已保存但校验未通过[/yellow]: {d.get('message')}"
            ),
        )
    except Exception as exc:
        _handle_error("auth import", exc, human)
    finally:
        svc.close()


@auth_app.command("logout")
def auth_logout_cmd(human: bool = typer.Option(False, "--human", "-H", help="人类可读输出")) -> None:
    """清除本地保存的凭据文件。"""
    svc = _get_service()
    try:
        res = svc.auth_logout()
        _emit("auth logout", res, human=human, human_render=lambda _: console.print("已清除本地凭据。"))
    except Exception as exc:
        _handle_error("auth logout", exc, human)
    finally:
        svc.close()


# ---- hub (LAN Multi-PC Team Coordination) ----


@hub_app.command("join")
def hub_join_cmd(
    hub_url: str = typer.Argument(..., help="队长主机面板地址，例如 http://192.168.1.20:8766"),
    machine: str = typer.Option("", "--machine", "-m", help="本机标识（如 PC-2，默认自动取主机名）"),
    token: str = typer.Option("", "--token", "-t", help="可选：队长机设置的队内口令 (CCB_HUB_TOKEN)"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """加入队长主机局域网 Hub：全队多台电脑多开 Agent 统一原子领题绝不撞题，同时各自使用队员本人账号。"""
    svc = _get_service()
    try:
        res = svc.hub_join(hub_url, token=token, machine_name=machine)
        _emit(
            "hub join",
            res,
            human=human,
            human_render=lambda d: console.print(
                f"[green]已加入队长主机 Hub[/green] {d['hub_url']} | 本机名: {d['machine_name']} | "
                f"当前赛项: {d['hub_info'].get('active_race_name')}"
            ),
        )
    except Exception as exc:
        _handle_error("hub join", exc, human)
    finally:
        svc.close()


@hub_app.command("status")
def hub_status_cmd(human: bool = typer.Option(False, "--human", "-H", help="人类可读输出")) -> None:
    """查看当前是否连接到队长主机 Hub。"""
    svc = _get_service()
    try:
        res = svc.hub_status()
        _emit(
            "hub status",
            res,
            ok=True,
            human=human,
            human_render=lambda d: console.print(
                f"[green]已连接队长 Hub[/green] {d.get('hub_url')} (本机: {d.get('machine_name')})"
                if d.get("connected")
                else f"[yellow]{d.get('message') or d.get('error')}[/yellow]"
            ),
        )
    except Exception as exc:
        _handle_error("hub status", exc, human)
    finally:
        svc.close()


@hub_app.command("leave")
def hub_leave_cmd(human: bool = typer.Option(False, "--human", "-H", help="人类可读输出")) -> None:
    """退出局域网多机 Hub 模式，切回单机模式。"""
    svc = _get_service()
    try:
        res = svc.hub_leave()
        _emit("hub leave", res, human=human, human_render=lambda _: console.print("已退出多机 Hub 模式。"))
    except Exception as exc:
        _handle_error("hub leave", exc, human)
    finally:
        svc.close()


# ---- race ----


@race_app.command("list")
def race_list_cmd(
    event_id: Optional[str] = typer.Option(None, "--event", "-e", help="赛事 ID（默认当前长城杯赛事）"),
    offline: bool = typer.Option(False, "--offline", help="仅读取本地已缓存赛项列表"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """拉取并列出当前长城杯赛事下的所有赛项（如演示赛、正式初赛）。"""
    svc = _get_service()
    try:
        if offline:
            res = {
                "event_id": svc.db.get_meta("event_id") or svc.config.event_id,
                "active_race_id": svc.get_active_race_id(),
                "races": svc.db.list_races(),
            }
        else:
            res = svc.sync_races(event_id=event_id)

        def _render(d: dict[str, Any]) -> None:
            tbl = Table(title=f"赛项列表 ({d.get('event_name') or d.get('event_id')})")
            tbl.add_column("当前")
            tbl.add_column("race_id")
            tbl.add_column("简称")
            tbl.add_column("名称")
            tbl.add_column("时间窗口")
            cur = d.get("active_race_id")
            for r in d.get("races") or []:
                tbl.add_row(
                    "*" if r["race_id"] == cur else "",
                    r["race_id"],
                    r.get("short_name") or "-",
                    r.get("name") or "-",
                    f"{r.get('start_time') or ''} ~ {r.get('end_time') or ''}",
                )
            console.print(tbl)

        _emit("race list", res, human=human, human_render=_render)
    except Exception as exc:
        _handle_error("race list", exc, human)
    finally:
        svc.close()


@race_app.command("use")
def race_use_cmd(
    race_id: str = typer.Argument(..., help="目标赛项 race_id"),
    name: Optional[str] = typer.Option(None, "--name", help="可选：自定义赛项显示名"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """切换当前活跃赛项（开赛后一键从演示赛切至正式赛）。"""
    svc = _get_service()
    try:
        res = svc.use_race(race_id, name=name)
        _emit(
            "race use",
            res,
            human=human,
            human_render=lambda d: console.print(
                f"[green]已切换当前赛项[/green]: {(d.get('race') or {}).get('name') or d['active_race_id']} ({d['active_race_id']})"
            ),
        )
    except Exception as exc:
        _handle_error("race use", exc, human)
    finally:
        svc.close()


@race_app.command("notices")
def race_notices_cmd(
    race_id: Optional[str] = typer.Option(None, "--race", help="指定赛项 ID"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """拉取并查看官方赛事公告 / Hint 更新。"""
    svc = _get_service()
    try:
        res = svc.sync_notices(race_id=race_id)

        def _render(d: dict[str, Any]) -> None:
            if not d["notices"]:
                console.print("暂无赛事公告。")
                return
            for n in d["notices"]:
                console.print(f"[bold]{n['title']}[/bold] ({n.get('created_time') or '-'})")
                console.print(f"  {n['content']}\n")

        _emit("race notices", res, human=human, human_render=_render)
    except Exception as exc:
        _handle_error("race notices", exc, human)
    finally:
        svc.close()


# ---- sync / list / show / next / claim / workers ----


@app.command("sync")
def sync_cmd(
    race_id: Optional[str] = typer.Option(None, "--race", help="指定赛项 ID（默认当前活跃赛项）"),
    direction: Optional[str] = typer.Option(None, "--category", "-c", help="按方向筛选同步"),
    solved_only: bool = typer.Option(False, "--solved-only", help="仅同步已解决状态，防重复做题"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """同步当前赛项题单与已解状态到本地 SQLite。"""
    svc = _get_service()
    try:
        res = svc.sync_challenges(race_id=race_id, direction=direction, solved_only=solved_only)
        _emit(
            "sync",
            res,
            human=human,
            human_render=lambda d: console.print(
                f"[green]同步完成[/green] 赛项 {d['race_id'][:8]} | 远端 {d['total_remote']} 题 | "
                f"更新 {d['challenges_synced']} 题 | 已解 {d['remote_solved_total']} 题"
            ),
        )
    except Exception as exc:
        _handle_error("sync", exc, human)
    finally:
        svc.close()


@app.command("list")
def list_cmd(
    category: Optional[str] = typer.Option(None, "--category", "-c", help="按分类筛选"),
    status: Optional[str] = typer.Option(
        None, "--status", "-s", help="按状态筛选（todo/in_progress/paused/deferred/skipped/given_up/solved）"
    ),
    search: Optional[str] = typer.Option(None, "--search", "-q", help="按题名或 ID 搜索"),
    limit: int = typer.Option(50, "--limit", "-n", min=1, max=500),
    offset: int = typer.Option(0, "--offset", min=0),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """查看当前赛项题目列表。"""
    svc = _get_service()
    try:
        res = svc.list_challenges(category=category, status=status, search=search, limit=limit, offset=offset)

        def _render(d: dict[str, Any]) -> None:
            tbl = Table(title=f"题目列表（共 {d['total']} 题，显示 {len(d['items'])} 题）")
            tbl.add_column("ID")
            tbl.add_column("状态")
            tbl.add_column("分类")
            tbl.add_column("分值", justify="right")
            tbl.add_column("题名")
            tbl.add_column("靶机")
            tbl.add_column("耗时", justify="right")
            tbl.add_column("解出数", justify="right")
            for c in d["items"]:
                tbl.add_row(
                    c["short_id"],
                    c["status"],
                    c["category"],
                    str(c["score"]),
                    c["title"],
                    "有" if c["with_scene"] else "-",
                    c["elapsed_human"],
                    str(c["solves_count"]),
                )
            console.print(tbl)

        _emit("list", res, human=human, human_render=_render)
    except Exception as exc:
        _handle_error("list", exc, human)
    finally:
        svc.close()


@app.command("show")
def show_cmd(
    challenge_id: str = typer.Argument(..., help="题目完整 ID 或前 8 位前缀"),
    refresh: bool = typer.Option(False, "--refresh", "-r", help="强制从平台重新拉取题面"),
    local: bool = typer.Option(False, "--local", "-l", help="仅读取本地缓存"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """查看题目详情、附件、提交记录与推理日志。"""
    svc = _get_service()
    try:
        data = svc.show_challenge(challenge_id, refresh=refresh, local_only=local)
        _emit(
            "show",
            data,
            human=human,
            human_render=lambda d: console.print(
                f"[bold]{d['short_id']} {d['title']}[/bold] [{d['category']} · {d['score']}分]\n"
                f"状态: {d['status']} | 耗时: {d['elapsed_human']} | 错次: {d['wrong_attempts']}/{d['max_wrong_attempts']}\n"
                f"动态靶机: {'有' if d['with_scene'] else '无'} | 附件: {d['attachment_name'] or d['attachment_url'] or '无'}\n"
                f"描述:\n{d['description'] or '(无)'}"
            ),
        )
    except Exception as exc:
        _handle_error("show", exc, human)
    finally:
        svc.close()


@app.command("next")
def next_cmd(
    category: Optional[str] = typer.Option(
        None, "--category", "-c", help="限定分类，支持逗号多选与中英别名（如 Web,PWN,Crypto）"
    ),
    exclude_category: Optional[str] = typer.Option(
        None, "--exclude-category", "-x", help="排除分类，支持逗号多选与中英别名（如 Crypto,Web,PWN）"
    ),
    worker: str = typer.Option(
        "auto",
        "--worker",
        "-w",
        help="子代理唯一标识（如 codex-1 / claude-1 / agy-1；传 auto 或省略时每次自动生成唯一 ID，多开不同 Agent 绝不互撞）",
    ),
    offline_only: bool = typer.Option(False, "--offline-only", help="仅领取离线无靶机题"),
    include_paused: bool = typer.Option(False, "--include-paused", help="允许包含 paused 题目"),
    deferred: bool = typer.Option(False, "--deferred", help="仅从「暂缓攻坚」(deferred) 分区认领题目"),
    first_blood: bool = typer.Option(
        False,
        "--first-blood",
        "--fb",
        help="一血优先模式：优先认领全场 0 解（solves_count=0）且分值从低到高的题目，冲刺一血/二血",
    ),
    strategy: str = typer.Option(
        "solves",
        "--strategy",
        help="选题策略：solves（稳分优先高解出）/ first-blood（0解抢一血）/ roi（冠军ROI：优先1-2解抢二血三血 -> 0解低分抢一血 -> 动态高分值）",
    ),
    min_solves: int = typer.Option(0, "--min-solves", min=0, help="最低解出人数（正式赛默认 0 以便开赛即可领题）"),
    start: bool = typer.Option(False, "--start", help="原子认领并立即开始（拉详情/下附件/开靶机/开始计时）"),
    no_download: bool = typer.Option(False, "--no-download", help="不自动下载附件"),
    no_env: bool = typer.Option(False, "--no-env", help="不自动启动靶机"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """原子认领下一道未做题目（默认稳分优先解出数高；加 --first-blood 开启一血优先模式）。"""
    svc = _get_service()
    eff_worker = _resolve_worker(worker)
    try:
        if start:
            res = svc.claim_next_and_start(
                worker_id=eff_worker,
                category=category,
                exclude_category=exclude_category,
                offline_only=offline_only,
                include_paused=include_paused,
                only_deferred=deferred,
                first_blood=first_blood,
                strategy=strategy,
                min_solves=min_solves,
                download=not no_download,
                start_env=not no_env,
            )
            _emit(
                "next",
                res,
                human=human,
                human_render=lambda d: console.print(
                    f"[green][{d.get('worker_id')}] 已认领[/green] {d['challenge']['short_id']} {d['challenge']['title']}\n"
                    f"工作目录: {d.get('workspace_path')}\n"
                    f"靶机: {(d.get('scene') or {}).get('target_url') or (d.get('scene_warning') or '无')}"
                    if "challenge" in d
                    else f"[yellow]{d.get('message')}[/yellow]"
                ),
            )
        else:
            rid = svc._require_race_id()
            status_filter = "deferred" if deferred else "todo"
            lst = svc.list_challenges(race_id=rid, category=category, status=status_filter, limit=200)
            items = lst["items"]
            if first_blood:
                items = sorted(items, key=lambda x: (0 if x["solves_count"] == 0 else 1, x["solves_count"], x["score"], x["id"]))
            picked = None
            for it in items:
                if it["remote_solved"]:
                    continue
                if offline_only and (it["with_scene"] or it["category"].lower() in ("web", "pwn")):
                    continue
                if min_solves > 0 and not first_blood and it["solves_count"] < min_solves:
                    continue
                picked = it
                break
            _emit(
                "next",
                {"picked": picked},
                human=human,
                human_render=lambda d: console.print(
                    f"推荐下一题: {d['picked']['short_id']} {d['picked']['title']} [{d['picked']['category']}]"
                    if d["picked"]
                    else "[yellow]暂无符合条件的待做题目。[/yellow]"
                ),
            )
    except Exception as exc:
        _handle_error("next", exc, human)
    finally:
        svc.close()


@app.command("claim")
def claim_cmd(
    count: int = typer.Option(3, "--count", "-n", min=1, max=12, help="批量认领数量"),
    prefix: str = typer.Option("sub", "--prefix", help="worker 前缀"),
    category: Optional[str] = typer.Option(None, "--category", "-c", help="限定分类（支持逗号多选，如 Web,PWN,Crypto）"),
    exclude_category: Optional[str] = typer.Option(None, "--exclude-category", "-x", help="排除分类（如 Crypto,Web,PWN）"),
    offline_only: bool = typer.Option(False, "--offline-only", help="仅认领离线题"),
    deferred: bool = typer.Option(False, "--deferred", help="仅从暂缓攻坚分区认领"),
    first_blood: bool = typer.Option(False, "--first-blood", "--fb", help="一血优先模式（优先认领 0 解题）"),
    strategy: str = typer.Option("solves", "--strategy", help="选题策略（solves / first-blood / roi）"),
    no_download: bool = typer.Option(False, "--no-download", help="不自动下载附件"),
    start_env: bool = typer.Option(False, "--start-env", help="为首题自动启动靶机"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """主代理一次性批量原子认领多道不重复题目分发给并行子代理。"""
    svc = _get_service()
    try:
        res = svc.claim_batch(
            count=count,
            prefix=prefix,
            category=category,
            exclude_category=exclude_category,
            offline_only=offline_only,
            only_deferred=deferred,
            first_blood=first_blood,
            strategy=strategy,
            download=not no_download,
            start_env=start_env,
        )
        _emit("claim", res, human=human)
    except Exception as exc:
        _handle_error("claim", exc, human)
    finally:
        svc.close()


@app.command("workers")
def workers_cmd(human: bool = typer.Option(False, "--human", "-H", help="人类可读输出")) -> None:
    """查看所有正在并行运行的子代理状态与靶机占用情况。"""
    svc = _get_service()
    try:
        res = svc.list_workers()
        _emit("workers", res, human=human)
    except Exception as exc:
        _handle_error("workers", exc, human)
    finally:
        svc.close()


# ---- lifecycle ----


@app.command("start")
def start_cmd(
    challenge_id: str = typer.Argument(..., help="题目 ID 或前 8 位前缀"),
    worker: str = typer.Option("auto", "--worker", "-w", help="子代理标识（默认 auto 自动生成防撞）"),
    no_download: bool = typer.Option(False, "--no-download", help="不自动下载附件"),
    no_env: bool = typer.Option(False, "--no-env", help="不自动启动靶机"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """开始指定题目（拉详情、建目录、下附件、开靶机并计时）。"""
    svc = _get_service()
    try:
        res = svc.start_challenge(
            challenge_id, worker_id=_resolve_worker(worker), download=not no_download, start_env=not no_env
        )
        _emit("start", res, human=human)
    except Exception as exc:
        _handle_error("start", exc, human)
    finally:
        svc.close()


@app.command("race-solve")
def race_solve_cmd(
    challenge_id: str = typer.Argument(..., help="高分难题 ID 或前 8 位前缀"),
    worker: str = typer.Option("auto", "--worker", "-w", help="当前赛马模型标识（如 codex-race / zcode-race / kimi-race）"),
    no_download: bool = typer.Option(False, "--no-download", help="不自动下载附件"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """多模型赛马攻坚模式（用于后半场高分防AK题）：允许多个不同模型在独立子目录 race_<worker>/ 并发攻克同一题，谁先出 Flag 谁赢！"""
    svc = _get_service()
    try:
        res = svc.race_solve(challenge_id, worker_id=_resolve_worker(worker), download=not no_download)
        _emit("race-solve", res, human=human)
    except Exception as exc:
        _handle_error("race-solve", exc, human)
    finally:
        svc.close()


@app.command("pause")
def pause_cmd(
    challenge_id: str = typer.Argument(..., help="题目 ID 或前缀"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """暂停题目计时。"""
    svc = _get_service()
    try:
        _emit("pause", svc.pause_challenge(challenge_id), human=human)
    except Exception as exc:
        _handle_error("pause", exc, human)
    finally:
        svc.close()


@app.command("resume")
def resume_cmd(
    challenge_id: str = typer.Argument(..., help="题目 ID 或前缀"),
    worker: Optional[str] = typer.Option(None, "--worker", "-w", help="子代理标识"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """恢复题目计时。"""
    svc = _get_service()
    try:
        _emit("resume", svc.resume_challenge(challenge_id, worker_id=worker), human=human)
    except Exception as exc:
        _handle_error("resume", exc, human)
    finally:
        svc.close()


@app.command("defer")
def defer_cmd(
    challenge_id: str = typer.Argument(..., help="题目 ID 或前缀"),
    reason: str = typer.Option("", "--reason", "-r", help="暂缓原因（如：题目繁杂/耗时较长）"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """暂缓攻坚：题目能做但过于繁杂/耗时，归入「暂缓攻坚」(deferred) 分区待后续复仇。"""
    svc = _get_service()
    try:
        _emit("defer", svc.defer_challenge(challenge_id, reason=reason), human=human)
    except Exception as exc:
        _handle_error("defer", exc, human)
    finally:
        svc.close()


@app.command("giveup")
def giveup_cmd(
    challenge_id: str = typer.Argument(..., help="题目 ID 或前缀"),
    reason: str = typer.Option("", "--reason", "-r", help="放弃原因"),
    complex_defer: bool = typer.Option(False, "--complex", "-c", help="归入「暂缓攻坚」分区（等价于 defer）"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """主动放弃题目并回收靶机（繁杂可解请用 defer 或 --complex）。"""
    svc = _get_service()
    try:
        _emit("giveup", svc.giveup_challenge(challenge_id, reason=reason, complex_defer=complex_defer), human=human)
    except Exception as exc:
        _handle_error("giveup", exc, human)
    finally:
        svc.close()


@app.command("reset")
def reset_cmd(
    challenge_id: str = typer.Argument(..., help="题目 ID 或前缀"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """重置题目为 todo 并清零本地错次。"""
    svc = _get_service()
    try:
        _emit("reset", svc.reset_challenge(challenge_id), human=human)
    except Exception as exc:
        _handle_error("reset", exc, human)
    finally:
        svc.close()


# ---- env ----


@env_app.command("status")
def env_status_cmd(human: bool = typer.Option(False, "--human", "-H", help="人类可读输出")) -> None:
    """查看当前活跃动态靶机状态与连接信息。"""
    svc = _get_service()
    try:
        _emit("env status", svc.env_status(), human=human)
    except Exception as exc:
        _handle_error("env status", exc, human)
    finally:
        svc.close()


@env_app.command("start")
def env_start_cmd(
    challenge_id: str = typer.Argument(..., help="题目 ID 或前缀"),
    worker: str = typer.Option("default", "--worker", "-w", help="子代理标识"),
    wait: int = typer.Option(0, "--wait", help="若靶机被其他子代理占用，最多等待秒数"),
    force: bool = typer.Option(False, "--force", help="强制关闭已有靶机并启动本题靶机"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """启动题目动态靶机并获取访问地址/端口/凭据。"""
    svc = _get_service()
    try:
        res = svc.env_start(challenge_id, worker_id=worker, wait_sec=wait, force=force)
        _emit("env start", res, human=human)
    except Exception as exc:
        _handle_error("env start", exc, human)
    finally:
        svc.close()


@env_app.command("stop")
def env_stop_cmd(
    challenge_id: Optional[str] = typer.Argument(None, help="可选：题目 ID 或前缀（默认关闭最近一个活跃靶机）"),
    all_scenes: bool = typer.Option(False, "--all", help="一键销毁全部运行中动态靶机"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """销毁活跃动态靶机（支持按题目 ID 单独销毁或 --all 全清）。"""
    svc = _get_service()
    try:
        _emit("env stop", svc.env_stop(challenge_id, all_scenes=all_scenes), human=human)
    except Exception as exc:
        _handle_error("env stop", exc, human)
    finally:
        svc.close()


@env_app.command("limit")
def env_limit_cmd(
    value: Optional[str] = typer.Argument(None, help="设置同时运行靶机上限：auto（自动探测平台上限）或数字 1~6；省略则查看当前设置"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """查看或设置动态靶机并发上限（默认 auto 自动探测平台真实上限，撞上限自动锁死防撞）。"""
    svc = _get_service()
    try:
        if value is None:
            res = svc.env_limit()
        elif value.strip().lower() == "auto":
            res = svc.env_limit(mode="auto")
        elif value.strip().isdigit():
            res = svc.env_limit(mode="manual", max_scenes=int(value.strip()))
        else:
            raise CcbError("参数仅支持 `auto` 或数字 `1~6`。")
        _emit(
            "env limit",
            res,
            human=human,
            human_render=lambda d: console.print(f"动态靶机上限策略: [bold]{d['label']}[/bold] (当前生效上限: {d['effective_limit']})"),
        )
    except Exception as exc:
        _handle_error("env limit", exc, human)
    finally:
        svc.close()


@env_app.command("extend")
def env_extend_cmd(
    challenge_id: Optional[str] = typer.Argument(None, help="可选：题目 ID 或前缀（默认延长当前活跃靶机）"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """延长当前活跃动态靶机的存活时间。"""
    svc = _get_service()
    try:
        res = svc.env_extend(challenge_id)
        _emit("env extend", res, human=human, human_render=lambda _: console.print("[green]已发送动态靶机延时请求并刷新状态。[/green]"))
    except Exception as exc:
        _handle_error("env extend", exc, human)
    finally:
        svc.close()


# ---- submit ----


@app.command("submit")
def submit_cmd(
    challenge_id: str = typer.Argument(..., help="题目 ID 或前缀"),
    flag: str = typer.Argument(..., help="待提交的 Flag"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """提交 Flag（正确自动停表并回收靶机；本地自动拦截重复错 Flag；错满 5 次自动跳过）。"""
    svc = _get_service()
    try:
        res = svc.submit_flag(challenge_id, flag)
        _emit(
            "submit",
            res,
            human=human,
            human_render=lambda d: console.print(
                f"[bold green]CORRECT![/bold green] {d['message']} (耗时 {d['challenge']['elapsed_human']})"
                if d.get("correct")
                else f"[bold yellow]WRONG[/bold yellow] {d['message']} ({d.get('wrong_attempts')}/{d.get('max_wrong_attempts')})"
            ),
        )
    except Exception as exc:
        _handle_error("submit", exc, human)
    finally:
        svc.close()


# ---- Rule-5 Reasoning Logs & Export ----


@app.command("log")
def log_cmd(
    challenge_id: str = typer.Argument(..., help="题目 ID 或前缀"),
    content: str = typer.Option(..., "--content", "-m", help="详细推理分析过程 / 脚本思路 / 验证输出"),
    stage: str = typer.Option(
        "analysis", "--stage", "-s", help="阶段标签（recon / analysis / solution / script / verify / flag / note）"
    ),
    summary: str = typer.Option("", "--summary", help="一句话摘要"),
    worker: Optional[str] = typer.Option(None, "--worker", "-w", help="子代理标识"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """记录一条大模型推理分析日志（用于赛后按赛事第 5 条要求导出提交裁判）。"""
    svc = _get_service()
    try:
        res = svc.add_reasoning_log(
            challenge_id=challenge_id,
            stage=stage,
            content=content,
            summary=summary,
            worker_id=worker,
        )
        _emit("log", res, human=human)
    except Exception as exc:
        _handle_error("log", exc, human)
    finally:
        svc.close()


@app.command("export-log")
def export_log_cmd(
    race_id: Optional[str] = typer.Option(None, "--race", help="指定赛项 ID（默认当前活跃赛项；传 all 导出全部）"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """一键导出完整大模型推理分析日志文件（Markdown + JSONL，符合赛事第 5 条裁判存档要求）。"""
    svc = _get_service()
    try:
        res = svc.export_reasoning_logs(race_id=race_id)
        _emit(
            "export-log",
            res,
            human=human,
            human_render=lambda d: console.print(
                f"[green]导出完成[/green] 共 {d['logs_count']} 条推理日志:\n"
                f"  Markdown: {d['markdown_path']}\n"
                f"  JSONL:    {d['jsonl_path']}"
            ),
        )
    except Exception as exc:
        _handle_error("export-log", exc, human)
    finally:
        svc.close()


@app.command("export-writeup")
def export_writeup_cmd(
    race_id: Optional[str] = typer.Option(None, "--race", help="指定赛项 ID（默认当前活跃赛项；传 all 导出全部）"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """一键汇总所有已解题的题干、Flag、推理日志与解题脚本，生成赛后 Write-up Markdown 初稿。"""
    svc = _get_service()
    try:
        res = svc.export_writeup(race_id=race_id)
        _emit(
            "export-writeup",
            res,
            human=human,
            human_render=lambda d: console.print(
                f"[green]Write-up 初稿已生成[/green]（{d['solved_count']} 题 · 内嵌 {d['embedded_scripts']} 份脚本）:\n"
                f"  {d['writeup_path']}"
            ),
        )
    except Exception as exc:
        _handle_error("export-writeup", exc, human)
    finally:
        svc.close()


@app.command("doctor")
def doctor_cmd(human: bool = typer.Option(False, "--human", "-H", help="人类可读输出")) -> None:
    """赛前 1 秒一键体检：检验登录态与 JWT 剩余时间、官方赛项接口、多机 Hub 与本机 CTF Python 解题库。"""
    svc = _get_service()
    try:
        res = svc.doctor()

        def _render(d: dict[str, Any]) -> None:
            auth = d["auth"]
            py = d["local_python"]
            console.print(f"[bold]认证状态:[/bold] {'[green]有效[/green]' if auth.get('authenticated') else '[red]未认证[/red]'} ({auth.get('username') or '-'}) · Token 剩余: {auth.get('token_remaining_human') or '未知'}")
            console.print(f"[bold]赛项发现:[/bold] {'[green]正常[/green]' if d['races'].get('ok') else '[red]失败[/red]'} · 当前赛项: {d['races'].get('active_race_id') or '-'}")
            console.print(f"[bold]本机 Python:[/bold] {py.get('version') or '未检测到'} ({py.get('installed_count')}/{py.get('total_checked')} 常用 CTF 库已就绪)" + (f" · 缺失: {', '.join(py.get('missing') or [])}" if py.get('missing') else ""))
            wsl = d.get("wsl") or {}
            if wsl.get("available"):
                console.print(f"[bold]WSL Linux:[/bold] [green]已就绪[/green] ({', '.join(wsl.get('distros') or [])}) · 可用工具: {', '.join(wsl.get('tools') or []) or '待安装'}")
            else:
                console.print("[bold]WSL Linux:[/bold] [dim]未安装发行版（可选；已装 WSL/Kali 的机器会自动启用 Linux 二进制/取证工具）[/dim]")
            for r in d.get("recommendations") or []:
                console.print(f"  -> {r}")

        _emit("doctor", res, ok=True, human=human, human_render=_render)
    except Exception as exc:
        _handle_error("doctor", exc, human)
    finally:
        svc.close()


# ---- kit (Built-in Zero-Dependency CTF Solver Toolkit) ----


@kit_app.command("decode")
def kit_decode_cmd(
    target: str = typer.Argument(..., help="待解码文本或文件路径（自动多层剥洋葱：Base64/32/16/85/58、Hex+zlib、URL、Morse、ROT13/Caesar、倒序等）"),
    max_depth: int = typer.Option(12, "--max-depth", min=1, max=20, help="最大递归剥层深度"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """内置零依赖多层编码自动剥洋葱（无需安装 Ciphey / Ares）。"""
    from .toolkit import decode_onion

    try:
        p = Path(target)
        raw = p.read_text(encoding="utf-8", errors="ignore") if (len(target) < 260 and p.is_file()) else target
        res = decode_onion(raw, max_depth=max_depth)

        def _render(d: dict[str, Any]) -> None:
            if d["found_flag"]:
                for h in d["flag_hits"]:
                    console.print(f"[bold green]HIT ({' -> '.join(h['steps']) or 'direct'})[/bold green]: {h['value']}")
            else:
                for it in d["deepest_decodings"][:5]:
                    console.print(f"[cyan]{' -> '.join(it['steps'])}[/cyan]: {it['preview']}")

        _emit("kit decode", res, human=human, human_render=_render)
    except Exception as exc:
        _handle_error("kit decode", exc, human)


@kit_app.command("rsa")
def kit_rsa_cmd(
    n: Optional[str] = typer.Option(None, "-n", help="模数 n（支持十进制或 0x 十六进制）"),
    e: Optional[str] = typer.Option(None, "-e", help="公钥指数 e"),
    c: Optional[str] = typer.Option(None, "-c", help="密文 c"),
    p: Optional[str] = typer.Option(None, "-p", help="已知素因子 p"),
    q: Optional[str] = typer.Option(None, "-q", help="已知素因子 q"),
    n2: Optional[str] = typer.Option(None, "--n2", help="共因子 GCD 攻击的第二模数 n2"),
    e2: Optional[str] = typer.Option(None, "--e2", help="共模攻击的第二公钥指数 e2"),
    c2: Optional[str] = typer.Option(None, "--c2", help="共模攻击的第二密文 c2"),
    pem: Optional[Path] = typer.Option(None, "--pem", help="从 RSA PEM 公钥/私钥文件自动读取 n 和 e"),
    factordb: bool = typer.Option(False, "--factordb", help="本地未解出时联网查 FactorDB"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """内置零依赖 10 合 1 RSA 自动攻击器（支持 --pem、自动剥离 PKCS#1 v1.5 填充与 FactorDB）。"""
    from .toolkit import _parse_int, attack_rsa

    try:
        res = attack_rsa(
            n=_parse_int(n),
            e=_parse_int(e),
            c=_parse_int(c),
            p=_parse_int(p),
            q=_parse_int(q),
            n2=_parse_int(n2),
            e2=_parse_int(e2),
            c2=_parse_int(c2),
            pem_path=pem,
            use_factordb=factordb,
        )

        def _render(d: dict[str, Any]) -> None:
            if d.get("solved"):
                pt = d.get("plaintext") or {}
                console.print(f"[bold green]SOLVED via {d.get('attack')}[/bold green] ({d.get('elapsed_sec')}s)")
                console.print(f"Plaintext: {pt.get('text')}")
            else:
                console.print(f"[yellow]未直接解出[/yellow]: {d.get('message')} (已尝试: {', '.join(d.get('tried') or [])})")

        _emit("kit rsa", res, human=human, human_render=_render)
    except Exception as exc:
        _handle_error("kit rsa", exc, human)


@kit_app.command("strings")
def kit_strings_cmd(
    file_path: str = typer.Argument(..., help="目标二进制/图片/附件文件路径"),
    min_len: int = typer.Option(5, "--min-len", min=4, max=64, help="最小字符串长度"),
    carve: bool = typer.Option(False, "--carve", help="自动提取并解压文件内隐藏的嵌入式 ZIP (PK\\x03\\x04)"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """跨平台零依赖 strings + 常见密码学常量(AES/SM4/TEA/MD5)识别 + 尾藏 ZIP 自动提取。"""
    from .toolkit import inspect_binary_strings

    try:
        res = inspect_binary_strings(Path(file_path), min_len=min_len, carve=carve)
        _emit("kit strings", res, human=human)
    except Exception as exc:
        _handle_error("kit strings", exc, human)


@kit_app.command("setup-env")
def kit_setup_env_cmd(
    python_libs: bool = typer.Option(False, "--python", help="一键用系统 python pip 安装 20 个常用 CTF Python 库"),
    crypto_attacks: bool = typer.Option(False, "--crypto-attacks", help="一键克隆 jvdsn/crypto-attacks 到 tools/crypto-attacks/"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """面向开源用户的零门槛环境引导：一键安装常用 CTF Python 库、克隆 crypto-attacks、输出 WSL/逆向 MCP 接入指引。"""
    from .toolkit import bootstrap_environment

    try:
        cfg = AppConfig.load()
        res = bootstrap_environment(
            cfg.root_dir,
            install_python=python_libs,
            clone_crypto_attacks=crypto_attacks,
        )

        def _render(d: dict[str, Any]) -> None:
            for a in d.get("actions") or []:
                console.print(f"[{'green' if a.get('ok') else 'red'}]{a['step']}[/]: {a.get('message') or a.get('path') or a.get('error') or 'done'}")
            console.print(f"\n[bold]Python CTF 推荐一键安装:[/bold]\n  {d['recommended_pip_command']}")
            console.print(f"\n[bold]WSL (Ubuntu/Kali) 推荐一键安装:[/bold]\n  {d['wsl_apt_command']}")
            console.print("\n[bold]推荐逆向反编译 MCP 扩展:[/bold]")
            for k, v in (d.get("recommended_reverse_mcp") or {}).items():
                console.print(f"  - {k}: {v}")

        _emit("kit setup-env", res, human=human, human_render=_render)
    except Exception as exc:
        _handle_error("kit setup-env", exc, human)


@app.command("scale-plan")
def scale_plan_cmd(
    lane: Optional[str] = typer.Option(None, "--lane", help="指定赛道: misc / core / flex / general"),
    agents: int = typer.Option(3, "--agents", min=1, max=8, help="本机同时运行的 Agent 窗口数（默认 3）"),
    min_per_agent: int = typer.Option(4, "--min-per-agent", min=4, max=12, help="每个 Agent 保底子代理数（默认 4 起步）"),
    race_id: Optional[str] = typer.Option(None, "--race", help="指定赛项 ID"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """按本机 CPU/内存配置 + 当前剩余题库压力，动态计算每个 Agent 的实时子代理并发数（保底 >=4）。"""
    svc = _get_service()
    try:
        res = svc.get_scaling_plan(race_id=race_id, lane=lane, agents=agents, min_per_agent=min_per_agent)
        sel_name = (res.get("selected_lane") or {}).get("lane")

        def _render(d: dict[str, Any]) -> None:
            hw = d["hardware"]
            console.print(
                f"[bold]本机硬件:[/bold] {hw['cpu_cores']}C · {hw['ram_total_gb'] or '?'}GB RAM "
                f"(可用 {hw['ram_avail_gb'] or '?'}GB · 负载 {hw['mem_load_pct'] or '?'}% · 档位 {hw['tier']})"
            )
            for name, info in d["lanes"].items():
                if sel_name and name != sel_name:
                    continue
                q = info["queue"]
                console.print(
                    f"  [cyan]{name:7s}[/cyan] -> 建议 [bold green]{info['recommended_now']}[/bold green] 路 "
                    f"(保底 {info['min_workers']} / 上限 {info['max_workers']} · 动作 {info['action']} · 待做 {q['todo']}/暂缓 {q['deferred']})"
                )
                console.print(f"           {info['reason']}")

        _emit("scale-plan", res, human=human, human_render=_render)
    except Exception as exc:
        _handle_error("scale-plan", exc, human)
    finally:
        svc.close()


@app.command("version")
def version_cmd(human: bool = typer.Option(False, "--human", "-H", help="人类可读输出")) -> None:
    """显示当前 ccb-cli 版本号。"""
    _emit("version", {"version": __version__}, human=human, human_render=lambda d: console.print(f"ccb-cli v{d['version']}"))


# ---- stats & dashboard ----


@app.command("stats")
def stats_cmd(
    race_id: Optional[str] = typer.Option(None, "--race", help="指定赛项 ID"),
    human: bool = typer.Option(False, "--human", "-H", help="人类可读输出"),
) -> None:
    """查看当前赛项进度、得分、耗时、分类统计与推理日志条数。"""
    svc = _get_service()
    try:
        res = svc.get_stats(race_id=race_id)
        _emit("stats", res, human=human)
    except Exception as exc:
        _handle_error("stats", exc, human)
    finally:
        svc.close()


@app.command("dashboard")
def dashboard_cmd(
    host: str = typer.Option("127.0.0.1", "--host", help="监听地址（队长机多机协同传 0.0.0.0）"),
    port: int = typer.Option(8766, "--port", "-p", help="监听端口（默认 8766，避免与 BugkuPanel 8765 冲突）"),
    lan: bool = typer.Option(False, "--lan", help="快捷开启局域网队长主机模式（等价于 --host 0.0.0.0）"),
    no_browser: bool = typer.Option(False, "--no-browser", help="不自动打开浏览器"),
) -> None:
    """启动本地实时进度 Web 面板（加 --lan 开启队长主机多机协同 Hub）。"""
    import uvicorn

    from .dashboard.app import create_app

    cfg = AppConfig.load()
    eff_host = "0.0.0.0" if lan else host
    cfg.panel_host = eff_host
    cfg.panel_port = port
    url = f"http://127.0.0.1:{port}"
    if not no_browser:
        def _open() -> None:
            time.sleep(0.9)
            webbrowser.open(url)

        threading.Thread(target=_open, daemon=True).start()

    console.print(f"[bold green]信安竞赛·长城杯进度面板已启动[/bold green]: {url} (bind={eff_host}:{port})")
    uvicorn.run(create_app(cfg, enable_background_radar=True), host=eff_host, port=port, log_level="warning")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
