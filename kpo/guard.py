"""The single gate every publish goes through (scheduler, API, CLI alike).
It re-reads the group from the database at publish time, so editing a post or a flag cannot
skip approval. Settings cannot switch these checks off; only limits within hard caps are tunable."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .content import similarity
from .db import parse_iso
from .settings import BROWSER_LIMITS_HARD, BUDGET_LIMIT_TL, MAX_DAILY_POSTS_HARD

def done_states(settings: dict) -> tuple:
    """Dry-run 'posts' count against limits only while dry run is on: switching to real mode
    must not treat groups as already posted to."""
    return ("published", "publishing", "dry_run") if settings["dry_run"] else ("published", "publishing")


class Denied(Exception):
    def __init__(self, reason: str, retry: bool = False, to_manual: bool = False):
        super().__init__(reason)
        self.reason, self.retry, self.to_manual = reason, retry, to_manual


# Platforms posted through a browser agent: every single post needs its own panel approval.
ALWAYS_APPROVE_PLATFORMS = {"facebook", "linkedin", "discord", "reddit"}


def requires_approval(group: dict, settings: dict | None = None) -> bool:
    via_agent = bool(settings and (settings.get("platforms") or {}).get(group["platform"], {}).get("via_agent"))
    return (group["category"] != "A" or group["official_status"] != "gayriresmi"
            or group["platform"] in ALWAYS_APPROVE_PLATFORMS or via_agent)


def has_valid_approval(c, post: dict) -> bool:
    if not post.get("approved_content_hash") or post["approved_content_hash"] != post["content_hash"]:
        return False
    row = c.execute(
        "SELECT 1 FROM approvals WHERE post_id=? AND action='approve' AND content_hash=? AND actor='panel'",
        (post["id"], post["content_hash"]),
    ).fetchone()
    return row is not None


def local_day_start_utc(now_utc: datetime, tz: str) -> datetime:
    local = now_utc.astimezone(ZoneInfo(tz))
    start = datetime.combine(local.date(), time(0, 0), tzinfo=ZoneInfo(tz))
    return start.astimezone(timezone.utc)


def in_work_hours(now_utc: datetime, settings: dict) -> bool:
    local = now_utc.astimezone(ZoneInfo(settings["timezone"])).time()
    start = time.fromisoformat(settings["work_hours"]["start"])
    end = time.fromisoformat(settings["work_hours"]["end"])
    return start <= local <= end


def authorize(c, post: dict, group: dict, settings: dict, adapter, now_utc: datetime) -> None:
    # 1. kill switches
    if settings["emergency_stop"]:
        raise Denied("Acil durdurma açık", retry=True)
    pstate = c.execute("SELECT * FROM platform_state WHERE platform=?", (group["platform"],)).fetchone()
    if pstate and pstate["stopped"]:
        raise Denied(f"{group['platform']} otomasyonu durduruldu: {pstate['reason']}", retry=True)
    if pstate and pstate["paused_until"] and parse_iso(pstate["paused_until"]) > now_utc:
        raise Denied(f"{group['platform']} hız sınırı nedeniyle {pstate['paused_until']} tarihine kadar duraklatıldı", retry=True)
    if not settings["platforms"].get(group["platform"], {}).get("enabled"):
        raise Denied(f"{group['platform']} platformu ayarlardan kapalı", retry=True)

    # 2. never-post groups
    if group["blacklisted"]:
        raise Denied("Grup kara listede")
    if group["category"] == "C":
        raise Denied(f"Grup C kategorisinde: {group['reason']}")

    # 3. money: budget is fixed at 0 TL
    spent = c.execute("SELECT COALESCE(SUM(amount_tl),0) FROM spend").fetchone()[0]
    cost = float(post.get("cost_tl") or 0) + float(getattr(adapter, "cost_per_action_tl", 0) or 0)
    if cost > 0 or spent + cost > BUDGET_LIMIT_TL:
        raise Denied(f"Ücret gerektiriyor ({cost} TL): bütçe 0 TL")

    # 4. approval (official/unknown groups ALWAYS need an explicit panel approval of this exact text+media)
    approved = has_valid_approval(c, post)
    need = requires_approval(group, settings)
    if need and not approved:
        raise Denied("Bu gönderi panelden açık onay olmadan paylaşılamaz (resmî/belirsiz grup ya da ajan ile "
                     "tarayıcıdan paylaşım)")
    if not need and not approved:
        if not settings["auto_post_enabled"]:
            raise Denied("Otomatik paylaşım kapalı", retry=True)
        if not settings["platforms"][group["platform"]].get("auto_post"):
            raise Denied(f"{group['platform']} için otomatik paylaşım kapalı", retry=True)
        if (group["score"] or 0) < settings["min_score_auto"]:
            raise Denied(f"Uygunluk puanı otomatik eşik altında ({group['score']} < {settings['min_score_auto']})")

    # 5. platform capability / membership
    if adapter is None or not adapter.supports_auto_post:
        raise Denied(getattr(adapter, "manual_reason", "Platform otomatik paylaşımı desteklemiyor"), to_manual=True)
    if not adapter.is_configured() and not settings["dry_run"]:
        raise Denied(f"{group['platform']} bağlantısı yapılandırılmamış", to_manual=True)
    if hasattr(adapter, "join") and not settings["dry_run"]:
        # The agent posts in the user's Chrome as whoever is active there; without the expected name it cannot notice
        # it is acting as the wrong profile or page, so it waits until the name is set.
        ident = ((settings.get("browser_agent") or {}).get("identities") or {}).get(group["platform"], "").strip()
        if not ident:
            raise Denied(f"Ayarlar › Ajan ile paylaşım: {group['platform']} için paylaşan hesap adı yazılmamış",
                         retry=True)
    aj = settings.get("auto_join", {})
    can_join = bool(aj.get("enabled")) and hasattr(adapter, "join")
    if group.get("join_status") == "questions_unanswerable" or \
            (group.get("join_status") == "rules_forbid" and not group.get("rules_override")):
        raise Denied(f"Gruba otomatik katılınamadı: {group.get('join_note') or group['join_status']}", to_manual=True)
    if group.get("join_status") == "pending" and group.get("join_requested_at"):
        recheck = parse_iso(group["join_requested_at"]) + timedelta(hours=aj.get("recheck_hours", 12))
        if now_utc < recheck:
            raise Denied("Üyelik isteği gönderildi, grup yöneticisinin onayı bekleniyor", retry=True)
    if group["is_member"] == 0 and not can_join:
        raise Denied("Hesap grupta değil: kullanıcı katılıp doğrulamayı yapmalı", to_manual=True)
    if group["can_send_links"] == 0 and ("http://" in post["text"] or "https://" in post["text"]):
        raise Denied("Grup link paylaşımına izin vermiyor", to_manual=True)

    # 6. duplicates: one post per group per cooldown window
    DONE = done_states(settings)
    counted = tuple(x for x in DONE if x != "publishing")
    cutoff = (now_utc - timedelta(days=settings["cooldown_days"])).isoformat(timespec="seconds")
    dup = c.execute(
        f"SELECT id FROM posts WHERE group_id=? AND id<>? AND status IN ({','.join('?' * len(DONE))}) "
        "AND (published_at IS NULL OR published_at>=?)",
        (group["id"], post["id"], *DONE, cutoff),
    ).fetchone()
    if dup:
        raise Denied(f"Bu gruba son {settings['cooldown_days']} günde zaten paylaşıldı (gönderi #{dup['id']})")

    # 7. pacing
    if not in_work_hours(now_utc, settings):
        raise Denied("Çalışma saatleri dışında", retry=True)
    limit = min(settings["daily_post_limit"], MAX_DAILY_POSTS_HARD)
    day_start = local_day_start_utc(now_utc, settings["timezone"]).isoformat(timespec="seconds")
    marks = ",".join("?" * len(counted))
    # posts still waiting for a group admin's review (Facebook) do not use up the daily/weekly allowance
    # and, by the user's decision, do not start the minimum gap between two posts either
    today = c.execute(f"SELECT COUNT(*) FROM posts p WHERE status IN ({marks}) AND published_at>=? AND COALESCE(p.platform_message_id,'')<>'agent-pending'",
                      (*counted, day_start)).fetchone()[0]
    if today >= limit:
        raise Denied(f"Günlük paylaşım limiti doldu ({today}/{limit})", retry=True)
    last = c.execute(
        "SELECT MAX(p.published_at) FROM posts p JOIN groups g ON g.id=p.group_id "
        f"WHERE g.platform=? AND p.status IN ({marks}) AND COALESCE(p.platform_message_id,'')<>'agent-pending'",
        (group["platform"], *counted)).fetchone()[0]
    if last and now_utc - parse_iso(last) < timedelta(hours=settings["min_hours_between_posts"]):
        raise Denied("Aynı platformda iki paylaşım arası süre dolmadı", retry=True)
    plim = settings.get("platform_limits", {}).get(group["platform"])
    if plim:
        hard = BROWSER_LIMITS_HARD
        q = ("SELECT COUNT(*) FROM posts p JOIN groups g ON g.id=p.group_id "
             f"WHERE g.platform=? AND p.status IN ({marks}) AND p.published_at>=? AND COALESCE(p.platform_message_id,'')<>'agent-pending'")
        n_day = c.execute(q, (group["platform"], *counted, day_start)).fetchone()[0]
        d_lim = min(plim["daily"], hard["daily_max"])
        if n_day >= d_lim:
            raise Denied(f"{group['platform']} günlük sınırı doldu ({n_day}/{d_lim})", retry=True)
        week_ago = (now_utc - timedelta(days=7)).isoformat(timespec="seconds")
        n_week = c.execute(q, (group["platform"], *counted, week_ago)).fetchone()[0]
        w_lim = min(plim["weekly"], hard["weekly_max"])
        if n_week >= w_lim:
            raise Denied(f"{group['platform']} haftalık sınırı doldu ({n_week}/{w_lim})", retry=True)
        gap = max(plim["min_hours"], hard["min_hours_floor"])
        if last and now_utc - parse_iso(last) < timedelta(hours=gap):
            raise Denied(f"{group['platform']} için iki paylaşım arası en az {gap:g} saat olmalı", retry=True)

    # 8. content rules
    low = post["text"].casefold()
    for w in settings["banned_words"]:
        if w and w.casefold() in low:
            raise Denied(f"Metinde yasaklı kelime: {w}")
    for row in c.execute(f"SELECT id, text FROM posts WHERE status IN ({marks}) AND id<>?", (*counted, post["id"])):
        if similarity(post["text"], row["text"]) >= 0.85:
            raise Denied(f"Metin daha önce paylaşılan #{row['id']} ile neredeyse aynı")
