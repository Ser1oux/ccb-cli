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
    cfg = AppConfig.load()
    cfg.ensure_dirs()
    host = "127.0.0.1"
    port = cfg.panel_port
    url = f"http://{host}:{port}"
    no_browser = os.environ.get("CCB_NO_BROWSER") == "1"

    if _port_in_use(host, port):
        print(f"长城杯进度面板已在运行: {url}")
        if not no_browser:
            webbrowser.open(url)
        return

    if not no_browser:
        def _open() -> None:
            time.sleep(1.0)
            webbrowser.open(url)

        threading.Thread(target=_open, daemon=True).start()

    print(f"信安竞赛·长城杯进度面板运行中: {url}（数据目录: {cfg.root_dir}）")
    uvicorn.run(create_app(cfg), host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
