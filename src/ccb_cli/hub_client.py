"""HTTP client for LAN Team Hub coordination (multi-PC zero-collision claiming & Rule-5 log aggregation)."""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

import httpx

from .ccb_client import CcbError, SceneBusyError


def get_local_lan_ips() -> list[str]:
    """Best-effort discovery of non-loopback LAN IPv4 addresses for captain setup display."""
    ips: list[str] = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                ips.append(ip)
        finally:
            s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = str(info[4][0])
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


def load_hub_config(hub_path: Path) -> dict[str, Any]:
    if not hub_path.exists():
        return {}
    try:
        data = json.loads(hub_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_hub_config(hub_path: Path, data: dict[str, Any]) -> None:
    hub_path.parent.mkdir(parents=True, exist_ok=True)
    hub_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


class HubClient:
    """Lightweight LAN client talking to Captain PC's CcbPanel Hub endpoints."""

    def __init__(self, hub_url: str, *, token: str = "", machine_name: str = "") -> None:
        self.hub_url = hub_url.rstrip("/")
        self.token = token.strip()
        self.machine_name = (machine_name or socket.gethostname() or "PC").strip()
        self._client = httpx.Client(
            base_url=self.hub_url,
            timeout=httpx.Timeout(15.0, connect=5.0),
            headers=self._headers(),
        )

    def _headers(self) -> dict[str, str]:
        hdrs = {"Accept": "application/json", "Content-Type": "application/json"}
        if self.token:
            hdrs["X-Hub-Token"] = self.token
        return hdrs

    def close(self) -> None:
        self._client.close()

    def qualify_worker(self, worker_id: str) -> str:
        w = (worker_id or "default").strip()
        if "/" in w:
            return w
        return f"{self.machine_name}/{w}"

    def _call(self, method: str, path: str, json_body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            resp = self._client.request(method, path, json=json_body, headers=self._headers())
        except httpx.HTTPError as exc:
            raise CcbError(f"无法连接队长主机 Hub ({self.hub_url}{path}): {exc}") from exc

        if resp.status_code == 409:
            detail = {}
            try:
                detail = resp.json().get("detail") or {}
            except Exception:
                pass
            if isinstance(detail, dict):
                raise SceneBusyError(
                    str(detail.get("message") or "队长主机提示全队靶机正被占用"),
                    active_scene=detail.get("active_scene"),
                )
            raise SceneBusyError(str(detail or "队长主机提示全队靶机正被占用"))

        if resp.status_code >= 400:
            msg = resp.text[:240]
            try:
                d = resp.json()
                msg = str(d.get("detail") or msg)
            except Exception:
                pass
            raise CcbError(f"队长主机 Hub 返回错误 (HTTP {resp.status_code}): {msg}")
        return resp.json()

    def info(self) -> dict[str, Any]:
        return self._call("GET", "/api/hub/info")

    def workers(self) -> dict[str, Any]:
        return self._call("GET", "/api/hub/workers")

    def sync_snapshot(self, *, race_id: str, race_name: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        return self._call(
            "POST",
            "/api/hub/sync-snapshot",
            {"race_id": race_id, "race_name": race_name, "items": items},
        )

    def claim(
        self,
        *,
        race_id: str | None,
        worker_id: str,
        category: str | None = None,
        exclude_category: str | None = None,
        offline_only: bool = False,
        include_paused: bool = False,
        only_deferred: bool = False,
        first_blood: bool = False,
        strategy: str = "solves",
        min_solves: int = 0,
    ) -> dict[str, Any]:
        return self._call(
            "POST",
            "/api/hub/claim",
            {
                "race_id": race_id,
                "worker_id": self.qualify_worker(worker_id),
                "category": category,
                "exclude_category": exclude_category,
                "offline_only": offline_only,
                "include_paused": include_paused,
                "only_deferred": only_deferred,
                "first_blood": first_blood,
                "strategy": strategy,
                "min_solves": min_solves,
            },
        )

    def report_status(
        self,
        *,
        race_id: str,
        challenge_id: str,
        status: str,
        worker_id: str | None = None,
        title: str | None = None,
        category: str | None = None,
        score: float | None = None,
        with_scene: bool | None = None,
        remote_solved: bool | None = None,
        solve_source: str | None = None,
        wrong_attempts: int | None = None,
        skip_reason: str | None = None,
        accumulated_sec: float | None = None,
    ) -> dict[str, Any]:
        return self._call(
            "POST",
            "/api/hub/report",
            {
                "race_id": race_id,
                "challenge_id": challenge_id,
                "status": status,
                "worker_id": self.qualify_worker(worker_id) if worker_id else None,
                "title": title,
                "category": category,
                "score": score,
                "with_scene": with_scene,
                "remote_solved": remote_solved,
                "solve_source": solve_source,
                "wrong_attempts": wrong_attempts,
                "skip_reason": skip_reason,
                "accumulated_sec": accumulated_sec,
            },
        )

    def scene_acquire(
        self, *, race_id: str, challenge_id: str, worker_id: str, force: bool = False
    ) -> dict[str, Any]:
        return self._call(
            "POST",
            "/api/hub/scene/acquire",
            {
                "race_id": race_id,
                "challenge_id": challenge_id,
                "worker_id": self.qualify_worker(worker_id),
                "force": force,
            },
        )

    def scene_update(
        self,
        *,
        race_id: str,
        challenge_id: str,
        worker_id: str,
        target_url: str | None,
        domains: list[dict[str, Any]],
        raw_info: str | None,
        expires_at: float | None,
    ) -> dict[str, Any]:
        return self._call(
            "POST",
            "/api/hub/scene/update",
            {
                "race_id": race_id,
                "challenge_id": challenge_id,
                "worker_id": self.qualify_worker(worker_id),
                "target_url": target_url,
                "domains": domains,
                "raw_info": raw_info,
                "expires_at": expires_at,
            },
        )

    def scene_release(self, *, challenge_id: str | None = None) -> dict[str, Any]:
        return self._call("POST", "/api/hub/scene/release", {"challenge_id": challenge_id})

    def push_log(
        self,
        *,
        race_id: str,
        challenge_id: str | None,
        worker_id: str | None,
        stage: str,
        summary: str,
        content: str,
        artifacts: list[str] | None = None,
    ) -> dict[str, Any]:
        return self._call(
            "POST",
            "/api/hub/log",
            {
                "race_id": race_id,
                "challenge_id": challenge_id,
                "worker_id": self.qualify_worker(worker_id) if worker_id else self.machine_name,
                "stage": stage,
                "summary": summary,
                "content": content,
                "artifacts": artifacts or [],
            },
        )
