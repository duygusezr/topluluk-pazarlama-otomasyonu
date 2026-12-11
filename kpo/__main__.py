"""Start the backend, scheduler and panel: python -m kpo"""
import logging
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from logging.handlers import RotatingFileHandler
from pathlib import Path

import uvicorn

from .app import create_app
from .config import load_env


def claim_port(host: str, port: int) -> socket.socket | None:
    """Bind the port before anything else starts, so a second copy exits without
    touching the database or starting a second scheduler."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: no port sharing
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        sock.bind((host, port))
    except OSError:
        sock.close()
        return None
    return sock


def open_panel(cfg: dict, wait: bool) -> None:
    """Open the panel in the default browser, logged in. The key travels in the URL fragment
    (#...), which the browser never sends to the server; the page stores it and wipes it."""
    base = f"http://{cfg['host']}:{cfg['port']}/"
    if wait:
        for _ in range(60):
            try:
                urllib.request.urlopen(base + "health", timeout=1)
                break
            except OSError:
                time.sleep(0.5)
    webbrowser.open(f"{base}#giris={cfg['admin_token']}")


def main() -> None:
    cfg = load_env()
    browser = "--no-browser" not in sys.argv
    sock = claim_port(cfg["host"], cfg["port"])
    if sock is None:
        print(f"\nSistem zaten çalışıyor, panel tarayıcıda açılıyor: http://{cfg['host']}:{cfg['port']}/\n")
        if browser:
            open_panel(cfg, wait=False)
        sys.exit(0)
    log_dir = Path(cfg["data_dir"]) / "logs"
    log_dir.mkdir(exist_ok=True)
    handlers = [logging.StreamHandler(sys.stdout),
                RotatingFileHandler(log_dir / "kpo.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    print(f"\nPanel: http://{cfg['host']}:{cfg['port']}/")
    print(f"Yönetici anahtarı: {os.path.join(cfg['data_dir'], 'admin_token.txt')} dosyasında")
    print("Bu pencere açık kaldığı sürece sistem çalışır.\n")
    if browser:
        threading.Thread(target=open_panel, args=(cfg, True), daemon=True).start()
    server = uvicorn.Server(uvicorn.Config(create_app(), log_level="warning"))
    server.run(sockets=[sock])


if __name__ == "__main__":
    main()
