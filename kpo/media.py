"""Pick an existing promo image/video for a group: language, platform format preference, size limits.

Format preference per platform (panel setting "media_format"):
  video_vertical   -> 9:16 Reels/Shorts style (mobile-first feeds and chats)
  video_horizontal -> 16:9 (desktop-heavy / professional feeds)
  image            -> cover image
  none             -> text only
If the preferred kind is missing or too big for the platform, it falls back to the other video
orientation, then to an image."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

from .config import BASE_DIR

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_EXT = {".mp4", ".mov"}
MB = 1024 * 1024
# upload limits of a normal (non-paid) account
MAX_BYTES = {"telegram": 50 * MB, "discord": 10 * MB, "facebook": 1024 * MB, "linkedin": 200 * MB}
FORMATS = ("video_vertical", "video_horizontal", "image", "none")
DEFAULT_FORMAT = {"telegram": "video_vertical", "facebook": "video_vertical", "linkedin": "video_horizontal",
                  "discord": "video_horizontal", "reddit": "none"}
SIZE_RE = re.compile(r"(\d{3,4})\s*x\s*(\d{3,4})")


def _lang_of(path: Path) -> str | None:
    s = path.as_posix().casefold()
    if any(k in s for k in ("_en", "english", "/en/", "promo_en", "reels_en")):
        return "en"
    if any(k in s for k in ("_tr", "turkce", "türkçe", "/tr/")):
        return "tr"
    return None


@lru_cache(maxsize=512)
def _probe(path: str, mtime: float) -> str | None:
    exe = shutil.which("ffprobe")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                              "stream=width,height", "-of", "json", path],
                             capture_output=True, text=True, timeout=15).stdout
        st = json.loads(out)["streams"][0]
        return "vertical" if st["height"] > st["width"] else "horizontal"
    except Exception:
        return None


def orientation_of(p: Path) -> str | None:
    n = p.as_posix().casefold()
    m = SIZE_RE.search(p.name)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        return "vertical" if h > w else "horizontal"
    if any(k in n for k in ("dikey", "vertical", "reels", "shorts", "tiktok", "9x16")):
        return "vertical"
    if any(k in n for k in ("yatay", "horizontal", "16x9", "youtube")):
        return "horizontal"
    if p.suffix.casefold() in VIDEO_EXT:
        return _probe(str(p), p.stat().st_mtime)
    return None


def list_media(settings: dict) -> list[dict]:
    out, seen = [], set()
    for d in settings.get("media_dirs", []):
        root = (BASE_DIR / d).resolve()
        if not root.exists():
            continue
        for p in root.rglob("*"):
            ext = p.suffix.casefold()
            if ext in IMAGE_EXT | VIDEO_EXT and p.is_file():
                size = p.stat().st_size
                if (p.name, size) in seen:  # same file copied into several folders
                    continue
                seen.add((p.name, size))
                out.append({"path": str(p), "kind": "video" if ext in VIDEO_EXT else "image",
                            "lang": _lang_of(p), "bytes": size, "name": p.name,
                            "orientation": orientation_of(p)})
    return sorted(out, key=lambda m: m["path"])


def format_for(settings: dict, platform: str) -> str:
    f = (settings.get("media_format") or {}).get(platform) or DEFAULT_FORMAT.get(platform, "image")
    return f if f in FORMATS else "image"


def candidates(settings: dict, platform: str, lang: str) -> list[dict]:
    """Media usable on this platform for this language (size limit applied)."""
    items = [m for m in list_media(settings) if m["lang"] in (lang, None)]
    limit = MAX_BYTES.get(platform)
    return [m for m in items if not limit or m["bytes"] <= limit]


def pick(settings: dict, platform: str, lang: str, audience: str | None, seed: int = 0) -> str | None:
    fmt = format_for(settings, platform)
    if fmt == "none":
        return None
    items = candidates(settings, platform, lang)
    want = {"video_vertical": "vertical", "video_horizontal": "horizontal"}.get(fmt)

    def rank(m):
        n = m["name"].casefold()
        score = 0
        if m["lang"] == lang:
            score += 8
        if want:
            if m["kind"] == "video" and m["orientation"] == want:
                score += 40
            elif m["kind"] == "video":
                score += 20  # other orientation still beats an image when video was asked for
            if m["kind"] == "video" and any(k in n for k in ("reels", "short", "39s")):
                score += 2   # short cut: better completion rate in feeds
        else:
            if m["kind"] == "image":
                score += 40
            if m["kind"] == "image" and any(k in n for k in ("kapak", "cover", "thumbnail")):
                score += 3
            if "1920x1080" in n or "1280x720" in n or "16x9" in n:
                score += 1
        return -score
    items.sort(key=rank)
    if not items:
        return None
    top = [m for m in items if rank(m) == rank(items[0])]
    return top[seed % len(top)]["path"]
