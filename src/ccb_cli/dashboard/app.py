"""FastAPI backend for the local 信安竞赛·长城杯 progress dashboard."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from ..ccb_client import CcbError
from ..config import AppConfig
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


class SyncRequest(BaseModel):
    race_id: str | None = None
    solved_only: bool = False


def create_app(config: AppConfig | None = None) -> FastAPI:
    cfg = config or AppConfig.load()
    app = FastAPI(title="信安竞赛·长城杯 AI 协同控制台", version="0.1.0")

    def get_svc() -> CcbService:
        return CcbService(cfg)

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        html_path = STATIC_DIR / "index.html"
        return HTMLResponse(
            html_path.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )

    @app.get("/api/overview")
    def api_overview(race_id: str | None = Query(None)) -> dict[str, Any]:
        svc = get_svc()
        try:
            stats = svc.get_stats(race_id=race_id)
            stats["root_dir"] = str(cfg.root_dir)
            return stats
        finally:
            svc.close()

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
    def api_stop_env() -> dict[str, Any]:
        svc = get_svc()
        try:
            return svc.env_stop()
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

    return app
