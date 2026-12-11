"""Notifications: always stored in the DB (panel), optionally pushed to a free ntfy.sh topic."""
from __future__ import annotations

import logging

import httpx

from .db import DB, now_iso

log = logging.getLogger("kpo")


def notify(db: DB, level: str, message: str, platform: str | None = None, settings: dict | None = None) -> None:
    with db.tx() as c:
        c.execute(
            "INSERT INTO notifications(level, platform, message, created_at) VALUES (?,?,?,?)",
            (level, platform, message, now_iso()),
        )
    getattr(log, "warning" if level in {"security", "failure"} else "info")("[%s] %s %s", level, platform or "", message)
    conf = (settings or {}).get("notifications") or {}
    topic = conf.get("ntfy_topic")
    if topic and level in conf.get("notify_on", []):
        try:
            httpx.post(f"https://ntfy.sh/{topic}", content=message.encode("utf-8"),
                       headers={"Title": f"Topluluk pazarlama otomasyonu: {level}"}, timeout=10)
        except Exception as exc:  # notification failure must never break a job
            log.warning("ntfy gönderilemedi: %s", exc)
