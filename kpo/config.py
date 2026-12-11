"""Environment: secrets come from .env (never from code), data lives in data/."""
from __future__ import annotations

import os
import secrets
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent  # application root


def _read_env_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_env() -> dict:
    _read_env_file(BASE_DIR / ".env")
    data_dir = Path(os.environ.get("KPO_DATA_DIR", BASE_DIR / "data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    token = os.environ.get("KPO_ADMIN_TOKEN")
    if not token:
        token_file = data_dir / "admin_token.txt"
        if not token_file.exists():
            token_file.write_text(secrets.token_urlsafe(24), encoding="utf-8")
        token = token_file.read_text(encoding="utf-8").strip()
    return {
        "data_dir": str(data_dir),
        "db_path": str(data_dir / "kpo.db"),
        "admin_token": token,
        "host": os.environ.get("KPO_HOST", "127.0.0.1"),
        "port": int(os.environ.get("KPO_PORT", "8765")),
        "reports_dir": str(data_dir / "reports"),
        "import_csv": os.environ.get("KPO_IMPORT_CSV") or str(BASE_DIR / "import" / "topluluklar.csv"),
    }


def env_media_dirs() -> list[str]:
    """Promo media folders from KPO_MEDIA_DIRS (separated by ';'). Default: ./media"""
    _read_env_file(BASE_DIR / ".env")
    raw = os.environ.get("KPO_MEDIA_DIRS", "")
    return [p.strip() for p in raw.split(";") if p.strip()] or ["media"]
