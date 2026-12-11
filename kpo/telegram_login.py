"""One-time Telegram login. Run: python -m kpo.telegram_login
Telegram sends a code to your app; you type it here. The session file stays in data/."""
import os
from pathlib import Path

from .config import load_env


def main() -> None:
    cfg = load_env()
    api_id, api_hash = os.environ.get("TG_API_ID"), os.environ.get("TG_API_HASH")
    if not (api_id and api_hash):
        raise SystemExit("Önce .env dosyasına TG_API_ID ve TG_API_HASH yazın (my.telegram.org > API development tools).")
    from telethon.sync import TelegramClient

    with TelegramClient(str(Path(cfg["data_dir"]) / "telegram"), int(api_id), api_hash) as client:
        me = client.get_me()
        print(f"Giriş tamam: {me.first_name} (@{me.username})")


if __name__ == "__main__":
    main()
