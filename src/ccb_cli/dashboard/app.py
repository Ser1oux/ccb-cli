"""FastAPI backend for the local 信安竞赛·长城杯 progress dashboard."""

from __future__ import annotations

import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

from .. import __version__
from ..ccb_client import CcbError
from ..config import AppConfig
from ..hub_client import get_local_lan_ips
from ..service import CcbService


def _resolve_static_dir() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cand = Path(meipass) / "ccb_cli" / "dashboard" / "static"
        if cand.exists():
            return cand
    return Path(__file__).resolve().parent / "static"


STATIC_DIR = _resolve_static_dir()


class ImportAuthRequest(BaseModel):
    credential: str


class UseRaceRequest(BaseModel):
    race_id: str
    name: str | None = None


class DeferRequest(BaseModel):
    reason: str = ""


class SubmitFlagRequest(BaseModel):
    flag: str


class SyncRequest(BaseModel):
    race_id: str | None = None
    solved_only: bool = False


class HubClaimRequest(BaseModel):
    race_id: str | None = None
    worker_id: str
    category: str | None = None
    exclude_category: str | None = None
    offline_only: bool = False
    include_paused: bool = False
    only_deferred: bool = False
    first_blood: bool = False
    strategy: str = "solves"
    min_solves: int = 0


class AutoSyncToggleRequest(BaseModel):
    enabled: bool


class HubReportRequest(BaseModel):
    race_id: str
    challenge_id: str
    status: str
    worker_id: str | None = None
    title: str | None = None
    category: str | None = None
    score: float | None = None
    with_scene: bool | None = None
    remote_solved: bool | None = None
    solve_source: str | None = None
    wrong_attempts: int | None = None
    skip_reason: str | None = None
    accumulated_sec: float | None = None


class HubSceneAcquireRequest(BaseModel):
    race_id: str
    challenge_id: str
    worker_id: str
    force: bool = False


class SceneLimitRequest(BaseModel):
    mode: str = "auto"
    max_scenes: int | None = None


class HubSceneUpdateRequest(BaseModel):
    race_id: str
    challenge_id: str
    worker_id: str
    target_url: str | None = None
    domains: list[dict[str, Any]] = []
    raw_info: str | None = None
    expires_at: float | None = None


class HubSceneReleaseRequest(BaseModel):
    challenge_id: str | None = None


class HubLogRequest(BaseModel):
    race_id: str
    challenge_id: str | None = None
    worker_id: str | None = None
    stage: str = "analysis"
    summary: str = ""
    content: str
    artifacts: list[str] = []


class HubSnapshotRequest(BaseModel):
    race_id: str
    race_name: str = ""
    items: list[dict[str, Any]] = []


def create_app(config: AppConfig | None = None, *, enable_background_radar: bool = False) -> FastAPI:
    cfg = config or AppConfig.load()
    app = FastAPI(title="信安竞赛·长城杯 AI 协同控制台", version=__version__)

    radar_state: dict[str, Any] = {
        "enabled": enable_background_radar,
        "interval_sec": 90,
        "last_run_at": None,
        "auto_backup_done_for": set(),
    }

    def get_svc() -> CcbService:
        return CcbService(cfg)

    def _radar_tick() -> None:
        svc = get_svc()
        try:
            stats = svc.get_stats()
            rid = stats.get("active_race_id")
            if stats.get("is_logged_in") and rid:
                try:
                    svc.sync_challenges(race_id=rid, solved_only=False)
                except Exception:
                    pass
                try:
                    svc.sync_notices(race_id=rid)
                except Exception:
                    pass
                radar_state["last_run_at"] = time.time()

            # 16:50 final-10-min automatic dual safety backup (Rule-5 log + Write-up draft)
            cw = stats.get("contest_window") or {}
            end_str = cw.get("end_time")
            if rid and end_str and rid not in radar_state["auto_backup_done_for"]:
                try:
                    end_ts = datetime.strptime(str(end_str)[:19], "%Y-%m-%d %H:%M:%S").timestamp()
                    rem = end_ts - time.time()
                    if 0 <= rem <= 600:
                        svc.export_reasoning_logs(race_id=rid)
                        svc.export_writeup(race_id=rid)
                        radar_state["auto_backup_done_for"].add(rid)
                        svc.db.log_event("export", "赛末 10 分钟自动双保险备份完成（推理日志 + Write-up 初稿）", race_id=rid)
                except Exception:
                    pass
        finally:
            svc.close()

    if enable_background_radar:
        def _radar_loop() -> None:
            time.sleep(15)
            while True:
                if radar_state["enabled"]:
                    try:
                        _radar_tick()
                    except Exception:
                        pass
                time.sleep(radar_state["interval_sec"])

        threading.Thread(target=_radar_loop, name="ccb-auto-radar", daemon=True).start()

    def _verify_hub_token(x_hub_token: str | None) -> None:
        if cfg.hub_token and (x_hub_token or "").strip() != cfg.hub_token:
            raise HTTPException(status_code=403, detail="队内 Hub 口令 (CCB_HUB_TOKEN) 不正确。")

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        html_path = STATIC_DIR / "index.html"
        return HTMLResponse(
            html_path.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )

    @app.get("/static/{asset_path:path}")
    def serve_static(asset_path: str) -> FileResponse:
        root = STATIC_DIR.resolve()
        target = (root / asset_path).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="Not found") from exc
        if not target.is_file() or target.name == "index.html":
            raise HTTPException(status_code=404, detail="Not found")
        suffix = target.suffix.lower()
        media_types = {
            ".woff2": "font/woff2",
            ".webp": "image/webp",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".jpg": "image/jpeg",
        }
        headers = (
            {"Cache-Control": "public, max-age=31536000, immutable"}
            if suffix in (".woff2", ".webp")
            else {"Cache-Control": "public, max-age=3600"}
        )
        return FileResponse(target, media_type=media_types.get(suffix), headers=headers)

    @app.get("/api/overview")
    def api_overview(race_id: str | None = Query(None)) -> dict[str, Any]:
        svc = get_svc()
        try:
            stats = svc.get_stats(race_id=race_id)
            stats["version"] = __version__
            stats["root_dir"] = str(cfg.root_dir)
            stats["hub_server"] = {
                "host": cfg.panel_host,
                "port": cfg.panel_port,
                "lan_enabled": cfg.panel_host in ("0.0.0.0", "::"),
                "lan_ips": get_local_lan_ips(),
                "token_required": bool(cfg.hub_token),
                "client_hub_url": cfg.hub_url or None,
                "machine_name": cfg.machine_name or None,
            }
            stats["auto_sync"] = {
                "enabled": bool(radar_state["enabled"]),
                "interval_sec": radar_state["interval_sec"],
                "last_run_at": radar_state["last_run_at"],
                "auto_backup_done": bool(stats.get("active_race_id") in radar_state["auto_backup_done_for"]),
            }
            stats["scaling"] = svc.get_scaling_plan(race_id=stats.get("active_race_id"))
            return stats
        finally:
            svc.close()

    @app.get("/api/scale-plan")
    def api_scale_plan(
        race_id: str | None = Query(None),
        lane: str | None = Query(None),
        agents: int = Query(3, ge=1, le=8),
        min_per_agent: int = Query(4, ge=4, le=12),
    ) -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.get_scaling_plan(race_id=race_id, lane=lane, agents=agents, min_per_agent=min_per_agent)
        finally:
            svc.close()

    @app.post("/api/autosync/toggle")
    def api_autosync_toggle(req: AutoSyncToggleRequest) -> dict[str, Any]:
        radar_state["enabled"] = bool(req.enabled)
        return {"enabled": radar_state["enabled"], "interval_sec": radar_state["interval_sec"]}

    @app.get("/api/auth/status")
    def api_auth_status() -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.auth_status()
        finally:
            svc.close()

    @app.post("/api/auth/import")
    def api_auth_import(req: ImportAuthRequest) -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.auth_import(req.credential)
        except CcbError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            svc.close()

    @app.post("/api/auth/logout")
    def api_auth_logout() -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.auth_logout()
        finally:
            svc.close()

    @app.post("/api/races/sync")
    def api_races_sync() -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.sync_races()
        except CcbError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            svc.close()

    @app.post("/api/races/use")
    def api_races_use(req: UseRaceRequest) -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.use_race(req.race_id, name=req.name)
        except CcbError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            svc.close()

    @app.post("/api/races/notices")
    def api_races_notices() -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.sync_notices()
        except CcbError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            svc.close()

    @app.post("/api/actions/sync")
    def api_sync_challenges(req: SyncRequest) -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.sync_challenges(race_id=req.race_id, solved_only=req.solved_only)
        except CcbError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            svc.close()

    @app.get("/api/challenges")
    def api_challenges(
        race_id: str | None = Query(None),
        category: str | None = Query(None),
        status: str | None = Query(None),
        search: str | None = Query(None),
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.list_challenges(
                race_id=race_id, category=category, status=status, search=search, limit=limit, offset=offset
            )
        finally:
            svc.close()

    @app.get("/api/challenges/{challenge_id}")
    def api_challenge_detail(challenge_id: str) -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.show_challenge(challenge_id, local_only=True)
        except CcbError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            svc.close()

    @app.get("/api/events")
    def api_events(limit: int = Query(60, ge=1, le=200)) -> dict[str, Any]:
        svc = get_svc()
        try:
            rid = svc.get_active_race_id()
            return {
                "events": svc.db.list_events(race_id=rid, limit=limit),
                "attempts": svc.db.list_attempts(race_id=rid, limit=min(limit, 50)),
                "reasoning_logs": svc.db.list_reasoning_logs(race_id=rid, limit=40),
            }
        finally:
            svc.close()

    @app.post("/api/actions/reset/{challenge_id}")
    def api_reset(challenge_id: str) -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.reset_challenge(challenge_id)
        except CcbError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            svc.close()

    @app.post("/api/actions/pause/{challenge_id}")
    def api_pause(challenge_id: str) -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.pause_challenge(challenge_id)
        except CcbError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            svc.close()

    @app.post("/api/actions/defer/{challenge_id}")
    def api_defer(challenge_id: str, req: DeferRequest | None = None) -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.defer_challenge(challenge_id, reason=req.reason if req else "")
        except CcbError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            svc.close()

    @app.post("/api/actions/env/stop")
    def api_stop_env(
        challenge_id: str | None = Query(None),
        all_scenes: bool = Query(False, alias="all"),
    ) -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.env_stop(challenge_id, all_scenes=all_scenes)
        except CcbError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            svc.close()

    @app.post("/api/actions/env/extend")
    def api_extend_env(challenge_id: str | None = Query(None)) -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.env_extend(challenge_id)
        except CcbError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            svc.close()

    @app.post("/api/actions/env/limit")
    def api_set_env_limit(req: SceneLimitRequest) -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.env_limit(mode=req.mode, max_scenes=req.max_scenes)
        except CcbError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            svc.close()

    @app.post("/api/actions/submit/{challenge_id}")
    def api_submit_flag(challenge_id: str, req: SubmitFlagRequest) -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.submit_flag(challenge_id, req.flag)
        except CcbError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            svc.close()

    @app.post("/api/actions/export-log")
    def api_export_log() -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.export_reasoning_logs()
        except CcbError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            svc.close()

    @app.post("/api/actions/export-writeup")
    def api_export_writeup() -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.export_writeup()
        except CcbError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            svc.close()

    @app.get("/api/doctor")
    def api_doctor() -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.doctor()
        finally:
            svc.close()

    # ---- LAN Team Hub Coordination Endpoints (Multi-PC Zero-Collision) ----

    @app.get("/api/hub/info")
    def api_hub_info(x_hub_token: str | None = Header(None)) -> dict[str, Any]:
        _verify_hub_token(x_hub_token)
        svc = get_svc()
        try:
            rid = svc.get_active_race_id()
            race = svc.db.get_race(rid) if rid else None
            w = svc.list_workers()
            return {
                "ok": True,
                "event_id": svc.db.get_meta("event_id") or cfg.event_id,
                "event_name": svc.db.get_meta("event_name") or "信安竞赛·长城杯",
                "active_race_id": rid,
                "active_race_name": (race or {}).get("name") or rid,
                "active_workers_count": w["active_workers_count"],
                "reasoning_logs_count": svc.db.count_reasoning_logs(race_id=rid),
            }
        finally:
            svc.close()

    @app.get("/api/hub/workers")
    def api_hub_workers(x_hub_token: str | None = Header(None)) -> dict[str, Any]:
        _verify_hub_token(x_hub_token)
        svc = get_svc()
        try:
            return svc.list_workers()
        finally:
            svc.close()

    @app.post("/api/hub/sync-snapshot")
    def api_hub_sync_snapshot(req: HubSnapshotRequest, x_hub_token: str | None = Header(None)) -> dict[str, Any]:
        _verify_hub_token(x_hub_token)
        svc = get_svc()
        try:
            if req.race_id:
                svc.use_race(req.race_id, name=req.race_name or None)
            count = 0
            for it in req.items:
                cid = str(it.get("id") or "").strip()
                if not cid:
                    continue
                svc.db.upsert_challenge_summary(
                    challenge_id=cid,
                    race_id=req.race_id,
                    title=str(it.get("title") or cid),
                    category=str(it.get("category") or "Unknown"),
                    score=float(it.get("score") or 0),
                    solves_count=int(it.get("solves_count") or 0),
                    online=bool(it.get("online", True)),
                    with_scene=bool(it.get("with_scene", False)),
                    remote_solved=bool(it.get("remote_solved", False)),
                )
                count += 1
            return {"ok": True, "synced": count}
        finally:
            svc.close()

    @app.post("/api/hub/claim")
    def api_hub_claim(req: HubClaimRequest, x_hub_token: str | None = Header(None)) -> dict[str, Any]:
        _verify_hub_token(x_hub_token)
        svc = get_svc()
        try:
            svc.reconcile_idle()
            rid = req.race_id or svc.get_active_race_id()
            if not rid:
                raise HTTPException(status_code=400, detail="队长主机尚未选择赛项，请先在队长机执行 ccb sync。")
            claimed = svc.db.atomic_claim_next(
                race_id=rid,
                worker_id=req.worker_id,
                category=req.category,
                exclude_category=req.exclude_category,
                offline_only=req.offline_only,
                include_paused=req.include_paused,
                only_deferred=req.only_deferred,
                first_blood=req.first_blood,
                strategy=req.strategy,
                min_solves=req.min_solves,
            )
            if claimed is None:
                return {"claimed": None, "race_id": rid, "message": "全队待做队列中暂无符合条件的未认领题目。"}
            svc.db.log_event(
                "start",
                f"[Hub -> {req.worker_id}] 分配题目 {claimed['title']} ({claimed['category']})",
                race_id=rid,
                challenge_id=claimed["id"],
            )
            return {"claimed": svc._serialize_challenge(claimed), "race_id": rid}
        finally:
            svc.close()

    @app.post("/api/hub/report")
    def api_hub_report(req: HubReportRequest, x_hub_token: str | None = Header(None)) -> dict[str, Any]:
        _verify_hub_token(x_hub_token)
        svc = get_svc()
        try:
            existing = svc.db.get_challenge(req.challenge_id)
            if existing is None:
                svc.db.upsert_challenge_summary(
                    challenge_id=req.challenge_id,
                    race_id=req.race_id,
                    title=req.title or req.challenge_id,
                    category=req.category or "Unknown",
                    score=float(req.score or 0),
                    with_scene=bool(req.with_scene),
                    remote_solved=bool(req.remote_solved),
                )
            fields: dict[str, Any] = {"status": req.status}
            if req.worker_id is not None:
                fields["worker_id"] = req.worker_id
            elif req.status == "todo":
                fields["worker_id"] = None
            if req.with_scene is not None:
                fields["with_scene"] = 1 if req.with_scene else 0
            if req.remote_solved is not None:
                fields["remote_solved"] = 1 if req.remote_solved else 0
            if req.solve_source is not None:
                fields["solve_source"] = req.solve_source
            if req.wrong_attempts is not None:
                fields["wrong_attempts"] = req.wrong_attempts
            if req.skip_reason is not None:
                fields["skip_reason"] = req.skip_reason
            elif req.status == "todo":
                fields["skip_reason"] = None
            if req.accumulated_sec is not None:
                fields["accumulated_sec"] = req.accumulated_sec
            if req.status != "in_progress":
                fields["active_session_start"] = None
            if req.status == "solved":
                import time as _t

                fields["solved_at"] = _t.time()
            svc.db.update_challenge_fields(req.challenge_id, **fields)
            if req.status in ("solved", "deferred", "given_up", "skipped"):
                svc.db.log_event(
                    "submit_ok" if req.status == "solved" else ("defer" if req.status == "deferred" else req.status),
                    f"[Hub <- {req.worker_id or 'teammate'}] {req.title or req.challenge_id[:8]} -> {req.status}"
                    + (f" ({req.skip_reason})" if req.skip_reason else ""),
                    race_id=req.race_id,
                    challenge_id=req.challenge_id,
                )
            return {"ok": True}
        finally:
            svc.close()

    @app.post("/api/hub/scene/acquire")
    def api_hub_scene_acquire(req: HubSceneAcquireRequest, x_hub_token: str | None = Header(None)) -> dict[str, Any]:
        _verify_hub_token(x_hub_token)
        svc = get_svc()
        try:
            lim = svc.db.get_scene_limit_config()
            cap = int(lim["effective_limit"])
            active = svc.db.list_active_scenes()
            already = [s for s in active if s["challenge_id"] == req.challenge_id]
            if not already:
                own_prev = [s for s in active if (s.get("worker_id") or s.get("challenge_worker_id")) == req.worker_id]
                for p in own_prev:
                    svc.db.clear_active_scene(p["challenge_id"])
                active = svc.db.list_active_scenes()
                if len(active) >= cap:
                    if req.force and active:
                        svc.db.clear_active_scene(active[0]["challenge_id"])
                    else:
                        holders = ", ".join(f"{s.get('worker_id') or '?'}({s.get('challenge_title') or s['challenge_id'][:6]})" for s in active[:4])
                        raise HTTPException(
                            status_code=409,
                            detail={
                                "message": f"全队动态靶机池已满 ({len(active)}/{cap}，{lim['label']})：{holders}",
                                "active_scene": svc._serialize_scene(active[0]),
                            },
                        )
            svc.db.set_active_scene(
                race_id=req.race_id,
                challenge_id=req.challenge_id,
                target_url=None,
                domains=[],
                raw_info="启动中...",
                started_at=None,
                expires_at=None,
                worker_id=req.worker_id,
            )
            return {"acquired": True, "scene_limit": lim}
        finally:
            svc.close()

    @app.post("/api/hub/scene/update")
    def api_hub_scene_update(req: HubSceneUpdateRequest, x_hub_token: str | None = Header(None)) -> dict[str, Any]:
        _verify_hub_token(x_hub_token)
        svc = get_svc()
        try:
            import time as _t

            svc.db.set_active_scene(
                race_id=req.race_id,
                challenge_id=req.challenge_id,
                target_url=req.target_url,
                domains=req.domains,
                raw_info=req.raw_info,
                started_at=_t.time(),
                expires_at=req.expires_at,
                worker_id=req.worker_id,
            )
            return {"ok": True}
        finally:
            svc.close()

    @app.post("/api/hub/scene/release")
    def api_hub_scene_release(req: HubSceneReleaseRequest, x_hub_token: str | None = Header(None)) -> dict[str, Any]:
        _verify_hub_token(x_hub_token)
        svc = get_svc()
        try:
            svc.db.clear_active_scene(req.challenge_id)
            return {"released": True}
        finally:
            svc.close()

    @app.post("/api/hub/log")
    def api_hub_log(req: HubLogRequest, x_hub_token: str | None = Header(None)) -> dict[str, Any]:
        _verify_hub_token(x_hub_token)
        svc = get_svc()
        try:
            res = svc.add_reasoning_log(
                challenge_id=req.challenge_id,
                stage=req.stage,
                summary=req.summary,
                content=req.content,
                worker_id=req.worker_id,
                artifacts=req.artifacts,
                race_id=req.race_id,
                forward_to_hub=False,
            )
            return res
        finally:
            svc.close()

    return app
