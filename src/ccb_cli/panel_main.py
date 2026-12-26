"""Standalone double-click entrypoint for CcbPanel.exe (port 8766)."""

from __future__ import annotations

import os
import socket
import threading
import time
import webbrowser

import uvicorn

from ccb_cli.config import AppConfig
from ccb_cli.dashboard.app import create_app


def _port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex((host, port)) == 0


def main() -> None:
    import sys

    cfg = AppConfig.load()
    cfg.ensure_dirs()
    if "--lan" in sys.argv:
        cfg.panel_host = "0.0.0.0"
    host = cfg.panel_host
    port = cfg.panel_port
    open_url = f"http://127.0.0.1:{port}"
    no_browser = os.environ.get("CCB_NO_BROWSER") == "1"

    if _port_in_use("127.0.0.1", port):
        print(f"长城杯进度面板已在运行: {open_url}")
        if not no_browser:
            webbrowser.open(open_url)
        return

    if not no_browser:
        def _open() -> None:
            time.sleep(1.0)
            webbrowser.open(open_url)

        threading.Thread(target=_open, daemon=True).start()

    mode_str = "【局域网队长主机 Hub 模式 0.0.0.0】" if host in ("0.0.0.0", "::") else "【单机模式】"
    print(f"信安竞赛·长城杯进度面板运行中 {mode_str}: {open_url}（数据目录: {cfg.root_dir}）")
    uvicorn.run(create_app(cfg, enable_background_radar=True), host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
