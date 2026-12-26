"""Configuration and path helpers for ccb-cli."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any


DEFAULT_BASE_URL = "https://ccb.xctf.org.cn"
DEFAULT_EVENT_ID = "01a278fc5cd07622984f80cce9060fd5"
DEFAULT_DEMO_RACE_ID = "3d7b0fe54253925b47244fcea8010240"
DEFAULT_MAX_WRONG_ATTEMPTS = 5
DEFAULT_MAX_SOLVE_TIME_SEC = 3600  # 1 hour
DEFAULT_IDLE_TIMEOUT_SEC = 600  # 10 minutes (auto-releases stalled agents so ZCode can take over seamlessly)
DEFAULT_MIN_REQUEST_INTERVAL_SEC = 0.35  # Polite pacing per Rule 7
DEFAULT_PANEL_HOST = "127.0.0.1"
DEFAULT_PANEL_PORT = 8766
DEFAULT_CONTEST_START = "2026-12-27 09:00:00"
DEFAULT_CONTEST_END = "2026-12-27 17:00:00"


def _default_root_dir() -> Path:
    if env_dir := os.environ.get("CCB_CLI_HOME"):
        return Path(env_dir).expanduser().resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path.cwd().resolve()


@dataclass
class AppConfig:
    root_dir: Path
    data_dir: Path
    db_path: Path
    auth_path: Path
    hub_path: Path
    workspaces_dir: Path
    exports_dir: Path
    logs_dir: Path
    base_url: str = DEFAULT_BASE_URL
    event_id: str = DEFAULT_EVENT_ID
    max_wrong_attempts: int = DEFAULT_MAX_WRONG_ATTEMPTS
    max_solve_time_sec: int = DEFAULT_MAX_SOLVE_TIME_SEC
    idle_timeout_sec: int = DEFAULT_IDLE_TIMEOUT_SEC
    min_request_interval_sec: float = DEFAULT_MIN_REQUEST_INTERVAL_SEC
    panel_host: str = DEFAULT_PANEL_HOST
    panel_port: int = DEFAULT_PANEL_PORT
    hub_url: str = ""
    hub_token: str = ""
    machine_name: str = ""

    @classmethod
    def load(cls, root_dir: Path | None = None) -> "AppConfig":
        root = (root_dir or _default_root_dir()).resolve()
        data_dir = root / "data"
        hub_path = data_dir / "hub.json"
        hub_file: dict[str, Any] = {}
        if hub_path.exists():
            try:
                raw = json.loads(hub_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    hub_file = raw
            except Exception:
                pass
        workspaces_dir = root / "workspaces"
        exports_dir = root / "exports"
        logs_dir = root / "logs"
        return cls(
            root_dir=root,
            data_dir=data_dir,
            db_path=data_dir / "ccb.db",
            auth_path=data_dir / "auth.json",
            hub_path=hub_path,
            workspaces_dir=workspaces_dir,
            exports_dir=exports_dir,
            logs_dir=logs_dir,
            base_url=os.environ.get("CCB_BASE_URL", DEFAULT_BASE_URL).rstrip("/"),
            event_id=os.environ.get("CCB_EVENT_ID", DEFAULT_EVENT_ID).strip(),
            max_wrong_attempts=int(
                os.environ.get("CCB_MAX_WRONG_ATTEMPTS", str(DEFAULT_MAX_WRONG_ATTEMPTS))
            ),
            max_solve_time_sec=int(
                os.environ.get("CCB_MAX_SOLVE_TIME_SEC", str(DEFAULT_MAX_SOLVE_TIME_SEC))
            ),
            idle_timeout_sec=int(
                os.environ.get("CCB_IDLE_TIMEOUT_SEC", str(DEFAULT_IDLE_TIMEOUT_SEC))
            ),
            min_request_interval_sec=float(
                os.environ.get("CCB_MIN_REQUEST_INTERVAL", str(DEFAULT_MIN_REQUEST_INTERVAL_SEC))
            ),
            panel_host=os.environ.get("CCB_PANEL_HOST", DEFAULT_PANEL_HOST).strip(),
            panel_port=int(os.environ.get("CCB_PANEL_PORT", str(DEFAULT_PANEL_PORT))),
            hub_url=os.environ.get("CCB_HUB_URL", str(hub_file.get("hub_url") or "")).strip().rstrip("/"),
            hub_token=os.environ.get("CCB_HUB_TOKEN", str(hub_file.get("hub_token") or "")).strip(),
            machine_name=os.environ.get("CCB_MACHINE_NAME", str(hub_file.get("machine_name") or "")).strip(),
        )

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.workspaces_dir.mkdir(parents=True, exist_ok=True)
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)


def load_auth_data(auth_path: Path) -> dict[str, Any]:
    if not auth_path.exists():
        return {}
    try:
        return json.loads(auth_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_auth_data(auth_path: Path, data: dict[str, Any]) -> None:
    auth_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(prefix=".auth_", suffix=".tmp", dir=str(auth_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, auth_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
