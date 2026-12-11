"""Settings live in the database and change only through the admin panel/API.
Hard limits below are code constants: no setting, job or AI output can raise them."""
from __future__ import annotations

import json

from .config import env_media_dirs
from .db import DB, now_iso

# ---- hard limits (not settable) ----
BUDGET_LIMIT_TL = 0.0
MAX_DAILY_POSTS_HARD = 10          # panel can set lower, never higher
MAX_DISCOVERY_QUERIES_PER_RUN = 6  # keeps Telegram search under its flood limits
MIN_HOURS_BETWEEN_SAME_PLATFORM_POSTS_HARD = 0.25
# Browser-posted platforms (personal account in Chrome): stricter, not raisable from the panel
BROWSER_LIMITS_HARD = {"daily_max": 3, "weekly_max": 12, "min_hours_floor": 2.0}
MAX_JOINS_PER_DAY_HARD = 5  # joining many groups quickly looks like spam

PLATFORMS = ["telegram", "facebook", "linkedin", "discord", "reddit"]
BROWSER_PLATFORMS = ["facebook", "linkedin", "discord", "reddit"]  # no posting API: manual or the AI CLI
AUDIENCES = ["veli", "ogretmen", "bt_ogretmen", "robotik_egitmen", "stem", "arduino",
             "ogrenci", "cocuk_gelisimi", "yazilim", "egitim_teknolojisi", "ucretsiz_kaynak"]

DEFAULTS: dict = {
    "dry_run": True,
    "emergency_stop": False,
    "auto_post_enabled": False,
    "platforms": {p: {"enabled": p in ("telegram", "facebook"), "auto_post": False, "discovery": p == "telegram",
                      "via_agent": False} for p in PLATFORMS},  # telegram: Telegram Web when the API is not connected
    # Platforms without a posting API: the AI CLI and its Chrome browser tools (each post still needs a panel approval)
    "browser_agent": {"identities": {p: "" for p in ["telegram", *BROWSER_PLATFORMS]}, "timeout_minutes": 10, "model": "",
                      "cli_path": ""},  # empty: the program's default name
    "daily_post_limit": 3,
    # The agent may join a group itself when a post is approved but the account is not a member.
    # Membership questions are answered only with the true facts in "profile".
    "auto_join": {"enabled": False, "daily_max": 3, "recheck_hours": 12,
                  "profile": "Kıvılcım adlı ücretsiz başlanabilen robotik ve kodlama eğitimi uygulamasını geliştiren "
                             "küçük bir ekibiz. Çocukların robotik, elektronik ve kodlama öğrenmesiyle ilgileniyoruz; "
                             "grupta paylaşılanları takip etmek ve uygun olduğunda uygulamamızı tanıtmak istiyoruz."},
    # The AI CLI as the AI: writes texts, second opinion on groups, picks media, finds communities,
    # daily analysis. It never publishes/approves and cannot change settings (see ai_agent.py).
    "ai_agent": {"enabled": False, "daily_call_limit": 30, "model": "",
                  "use_for": {"write": True, "classify": True, "media": True, "discover": False,
                              "daily_analysis": True}},
    # media kind per platform: video_vertical (Reels 9:16) | video_horizontal (16:9) | image | none
    "media_format": {"telegram": "video_vertical", "facebook": "video_vertical", "linkedin": "video_horizontal",
                     "discord": "video_horizontal", "reddit": "none"},
    # per-platform pacing for platforms posted through the browser
    "platform_limits": {
        "facebook": {"daily": 2, "weekly": 6, "min_hours": 4.0},
        "linkedin": {"daily": 1, "weekly": 3, "min_hours": 24.0},
        "discord": {"daily": 1, "weekly": 4, "min_hours": 8.0},
        "reddit": {"daily": 1, "weekly": 2, "min_hours": 48.0},
    },
    "min_hours_between_posts": 2.0,
    "cooldown_days": 60,
    "min_score_auto": 65,
    "discovery_interval_hours": 3.0,
    "analysis_interval_hours": 2.0,
    "queue_interval_hours": 1.0,
    "engagement_interval_hours": 6.0,
    "report_hour": 23,
    "work_hours": {"start": "10:00", "end": "21:00"},
    "timezone": "Europe/Istanbul",
    "audiences": AUDIENCES,
    "languages": ["tr", "en"],
    "discovery_keywords": {
        "tr": ["robotik kodlama", "kodlama öğretmenleri", "bilişim öğretmenleri", "sınıf öğretmenleri",
               "arduino", "stem eğitimi", "veli", "anneler", "çocuk gelişimi", "bilsem", "deneyap",
               "elektronik proje", "yazılım öğrenme"],
        "en": ["robotics education", "coding for kids", "arduino", "stem teachers", "homeschool",
               "computer science teachers", "electronics projects"],
    },
    "discovery_queries_per_run": 4,
    "banned_words": ["garanti", "kesin sonuç", "bilimsel olarak kanıtlanmış", "%100", "guaranteed",
                     "scientifically proven", "XRealm"],
    "blacklist_keywords": ["kumar", "bahis", "casino", "crypto", "kripto", "+18", "toptan", "wholesale"],
    "llm": {"provider": "template", "ollama_url": "http://localhost:11434", "model": "qwen2.5:7b"},
    "links": {
        "android": "https://play.google.com/store/apps/details?id=com.kivilcim.kivilcim",
        "ios_tr": "https://apps.apple.com/tr/app/id6838633247",
        "ios": "https://apps.apple.com/app/id6838633247",
    },
    "campaign_text": {"tr": "", "en": ""},
    "notifications": {"ntfy_topic": "", "notify_on": ["security", "failure", "approval", "report"]},
    "media_dirs": env_media_dirs(),
}

_VALIDATORS = {
    "daily_post_limit": lambda v: isinstance(v, int) and 0 <= v <= MAX_DAILY_POSTS_HARD,
    "min_hours_between_posts": lambda v: isinstance(v, (int, float)) and v >= MIN_HOURS_BETWEEN_SAME_PLATFORM_POSTS_HARD,
    "cooldown_days": lambda v: isinstance(v, int) and 7 <= v <= 365,
    "min_score_auto": lambda v: isinstance(v, int) and 0 <= v <= 100,
    "discovery_interval_hours": lambda v: isinstance(v, (int, float)) and 0.5 <= v <= 168,
    "analysis_interval_hours": lambda v: isinstance(v, (int, float)) and 0.25 <= v <= 168,
    "queue_interval_hours": lambda v: isinstance(v, (int, float)) and 0.1 <= v <= 48,
    "engagement_interval_hours": lambda v: isinstance(v, (int, float)) and 0.5 <= v <= 168,
    "report_hour": lambda v: isinstance(v, int) and 0 <= v <= 23,
    "discovery_queries_per_run": lambda v: isinstance(v, int) and 0 <= v <= MAX_DISCOVERY_QUERIES_PER_RUN,
    "dry_run": lambda v: isinstance(v, bool),
    "auto_join": lambda v: isinstance(v, dict) and isinstance(v.get("enabled"), bool)
        and isinstance(v.get("daily_max"), int) and 0 <= v["daily_max"] <= MAX_JOINS_PER_DAY_HARD
        and isinstance(v.get("recheck_hours"), (int, float)) and 6 <= v["recheck_hours"] <= 168
        and isinstance(v.get("profile"), str) and 20 <= len(v["profile"]) <= 600,
    "ai_agent": lambda v: isinstance(v, dict) and isinstance(v.get("enabled"), bool)
        and isinstance(v.get("daily_call_limit"), int) and 0 <= v["daily_call_limit"] <= 100
        and isinstance(v.get("use_for"), dict) and all(isinstance(x, bool) for x in v["use_for"].values())
        and set(v["use_for"]) <= {"write", "classify", "media", "discover", "daily_analysis"},
    "media_format": lambda v: isinstance(v, dict) and set(v) <= set(PLATFORMS) and all(
        x in ("video_vertical", "video_horizontal", "image", "none") for x in v.values()),
    "platform_limits": lambda v: isinstance(v, dict) and set(v) == set(BROWSER_PLATFORMS) and all(
        isinstance(x.get("daily"), int) and 0 <= x["daily"] <= BROWSER_LIMITS_HARD["daily_max"]
        and isinstance(x.get("weekly"), int) and 0 <= x["weekly"] <= BROWSER_LIMITS_HARD["weekly_max"]
        and isinstance(x.get("min_hours"), (int, float)) and x["min_hours"] >= BROWSER_LIMITS_HARD["min_hours_floor"]
        for x in v.values()),
    "browser_agent": lambda v: isinstance(v, dict) and isinstance(v.get("timeout_minutes", 10), int)
                               and 3 <= v.get("timeout_minutes", 10) <= 20,
    "emergency_stop": lambda v: isinstance(v, bool),
    "auto_post_enabled": lambda v: isinstance(v, bool),
}


class SettingsError(ValueError):
    pass


class Settings:
    def __init__(self, db: DB):
        self.db = db

    def all(self) -> dict:
        with self.db.read() as c:
            rows = c.execute("SELECT key, value FROM settings").fetchall()
        data = json.loads(json.dumps(DEFAULTS))
        for r in rows:
            if r["key"] in DEFAULTS:
                data[r["key"]] = json.loads(r["value"])
        return data

    def get(self, key: str):
        return self.all()[key]

    def update(self, changes: dict, actor: str) -> dict:
        """Only the admin panel/API (actor='panel') or tests may write settings."""
        if actor not in {"panel", "test", "cli"}:
            raise SettingsError("Ayarları yalnızca yönetim paneli değiştirebilir.")
        for key, value in changes.items():
            if key not in DEFAULTS:
                raise SettingsError(f"Bilinmeyen ayar: {key}")
            check = _VALIDATORS.get(key)
            if check and not check(value):
                raise SettingsError(f"Geçersiz değer: {key}={value!r}")
            if key == "platforms":
                for p, conf in value.items():
                    if p not in PLATFORMS or not isinstance(conf, dict):
                        raise SettingsError(f"Geçersiz platform ayarı: {p}")
        with self.db.tx() as c:
            for key, value in changes.items():
                c.execute(
                    "INSERT INTO settings(key, value, updated_at, updated_by) VALUES (?,?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at, updated_by=excluded.updated_by",
                    (key, json.dumps(value, ensure_ascii=False), now_iso(), actor),
                )
        return self.all()
