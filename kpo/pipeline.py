"""Jobs: discover -> analyze -> write -> queue/publish -> engagement -> learn -> report."""
from __future__ import annotations

import csv
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import classifier, content, media
from .db import DB, now_iso, parse_iso, row_to_dict
from .guard import Denied, authorize, requires_approval
from .notify import notify
from .platforms.base import (Candidate, ManualOnly, NotAllowed, NotMember, PlatformAdapter, PlatformError,
                             PublishResult, RateLimited, SecurityWarning)
from .settings import MAX_DISCOVERY_QUERIES_PER_RUN, MAX_JOINS_PER_DAY_HARD, Settings

ACTIVE_POST_STATES = ("draft", "pending_approval", "approved", "scheduled", "manual_queue", "publishing")


@dataclass
class Context:
    db: DB
    settings: Settings
    adapters: dict[str, PlatformAdapter]
    reports_dir: str = "data/reports"
    clock: callable = field(default=lambda: datetime.now(timezone.utc))
    sleep: callable = field(default=time.sleep)
    brain: object = None  # ai_agent.AgentBrain, optional


# ---------------- live activity (panel) ----------------
def activity_start(ctx: Context, kind: str, post_id: int | None, group: dict, step: str) -> int:
    ts = now_iso()
    with ctx.db.tx() as c:
        return c.execute("INSERT INTO activity(kind, post_id, group_name, platform, step, started_at, updated_at) "
                         "VALUES (?,?,?,?,?,?,?)", (kind, post_id, group.get("name"), group.get("platform"), step, ts,
                                                    ts)).lastrowid


def activity_step(ctx: Context, aid: int, step: str) -> None:
    with ctx.db.tx() as c:
        c.execute("UPDATE activity SET step=?, updated_at=? WHERE id=? AND finished_at IS NULL", (step[:200], now_iso(), aid))


def activity_end(ctx: Context, aid: int, outcome: str, message: str = "", url: str | None = None) -> None:
    ts = now_iso()
    with ctx.db.tx() as c:
        c.execute("UPDATE activity SET outcome=?, message=?, url=?, finished_at=?, updated_at=? WHERE id=?",
                  (outcome, (message or "")[:500], url, ts, ts, aid))


def activity_waiting(ctx: Context, post_id: int, group: dict, reason: str) -> None:
    """A post that is approved but has to wait: shown once per reason (not every queue run)."""
    with ctx.db.read() as c:
        last = c.execute("SELECT message FROM activity WHERE post_id=? ORDER BY id DESC LIMIT 1", (post_id,)).fetchone()
    if last and last["message"] == reason:
        return
    aid = activity_start(ctx, "wait", post_id, group, "Sırada")
    activity_end(ctx, aid, "waiting", reason)


def _watch(ctx: Context, adapter, aid: int) -> None:
    if hasattr(adapter, "on_step"):
        adapter.on_step = lambda text: activity_step(ctx, aid, text)


# ---------------- groups ----------------
def upsert_candidate(ctx: Context, cand: Candidate, source: str) -> bool:
    """Returns True when the group is new. (platform, external_id) is UNIQUE: no duplicates."""
    with ctx.db.tx() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO groups(platform, external_id, name, url, members, kind, description, language, "
            "source, discovered_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (cand.platform, cand.external_id.strip().lower(), cand.name, cand.url, cand.members, cand.kind,
             cand.description, cand.language, source, now_iso()),
        )
        if cur.rowcount == 0 and cand.members:
            c.execute("UPDATE groups SET members=? WHERE platform=? AND external_id=?",
                      (cand.members, cand.platform, cand.external_id.strip().lower()))
        return cur.rowcount == 1


def discovery_run(ctx: Context) -> dict:
    s = ctx.settings.all()
    found, new, errors = 0, 0, []
    budget = min(s["discovery_queries_per_run"], MAX_DISCOVERY_QUERIES_PER_RUN)
    # rotate through keywords so each run asks different questions
    with ctx.db.read() as c:
        row = c.execute("SELECT value FROM strategy WHERE key='discovery_cursor'").fetchone()
    cursor = int(row["value"]) if row else 0
    queries = [(lang, q) for lang in s["languages"] for q in s["discovery_keywords"].get(lang, [])]
    budget = min(budget, len(queries))  # never ask the same question twice in one run
    for name, adapter in ctx.adapters.items():
        conf = s["platforms"].get(name, {})
        if not (conf.get("enabled") and conf.get("discovery") and adapter.supports_discovery and adapter.is_configured()):
            continue
        if _platform_blocked(ctx, name):
            continue
        for i in range(budget):
            if not queries:
                break
            lang, q = queries[(cursor + i) % len(queries)]
            try:
                for cand in adapter.discover(q):
                    cand.language = cand.language or lang
                    found += 1
                    new += upsert_candidate(ctx, cand, f"keşif:{q}")
            except RateLimited as e:
                _pause_platform(ctx, name, e.seconds, str(e))
                break
            except SecurityWarning as e:
                _stop_platform(ctx, name, str(e))
                break
            except PlatformError as e:
                errors.append(f"{name}: {e}")
                break
            ctx.sleep(20)  # be gentle with search APIs
    # platforms without a search API: the agent looks in Chrome (read only, never joins)
    if ctx.brain is not None and ctx.brain.uses("discover") and queries:
        for k, name in enumerate(("facebook", "telegram", "linkedin", "reddit", "discord")):
            conf = s["platforms"].get(name, {})
            if not (conf.get("enabled") and conf.get("discovery") and conf.get("via_agent")):
                continue
            api = getattr(ctx.adapters.get(name), "api", None)
            if name == "telegram" and api is not None and api.is_configured():
                continue  # the Telegram API already searched above
            if _platform_blocked(ctx, name):
                continue
            lang, q = queries[(cursor + k) % len(queries)]  # each platform gets a different keyword
            for d in ctx.brain.discover(name, q):
                ext = d["url"].rstrip("/").split("/")[-1] or d["url"]
                found += 1
                new += upsert_candidate(ctx, Candidate(name, ext, d["name"], d["url"], d["members"],
                                                       description=d["description"],
                                                       language=d["language"] or lang), f"ai:{q}")
    with ctx.db.tx() as c:
        c.execute("INSERT INTO strategy(key,value,updated_at) VALUES('discovery_cursor',?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                  (str(cursor + budget), now_iso()))
    return {"found": found, "new": new, "errors": errors}


def analyze_group(ctx: Context, group_id: int, fetch: bool = True) -> dict:
    s = ctx.settings.all()
    with ctx.db.read() as c:
        g = row_to_dict(c.execute("SELECT * FROM groups WHERE id=?", (group_id,)).fetchone())
    adapter = ctx.adapters.get(g["platform"])
    recent_text = ""
    if fetch and adapter and adapter.is_configured() and not _platform_blocked(ctx, g["platform"]):
        try:
            d = adapter.fetch_details(g)
            for k in ("description", "rules_text", "members", "activity_per_week", "kind"):
                if getattr(d, k) is not None:
                    g[k] = getattr(d, k)
            g["is_member"] = None if d.is_member is None else int(d.is_member)
            g["can_send_links"] = None if d.can_send_links is None else int(d.can_send_links)
            g["can_send_media"] = None if d.can_send_media is None else int(d.can_send_media)
            g["can_send_messages"] = d.can_send_messages
            recent_text = "\n".join(d.recent_texts)
        except RateLimited as e:
            _pause_platform(ctx, g["platform"], e.seconds, str(e))
            raise
        except SecurityWarning as e:
            _stop_platform(ctx, g["platform"], str(e))
            raise
    g["recent_text"] = recent_text
    a = classifier.analyze(g, s["blacklist_keywords"])
    a = classifier.stricter(a, content.llm_classify(g, s["llm"]))
    if ctx.brain is not None and ctx.brain.uses("classify"):
        a = classifier.stricter(a, ctx.brain.classify(g))  # can only make the decision stricter
    manual = g.get("manual_category")
    if manual in ("A", "B", "C"):  # a human decision (panel or CSV) beats the automatic one
        a.category = manual
        a.status = {"A": "Paylaşıma hazır", "B": "Onay bekliyor", "C": "Grup kuralları nedeniyle uygun değil"}[manual]
        a.reason = f"elle belirlendi ({manual}); otomatik: {a.reason}"
        if manual == "B" and a.official_status == "gayriresmi":
            a.official_status = "belirsiz"
    with ctx.db.tx() as c:
        c.execute(
            "UPDATE groups SET description=?, rules_text=?, members=?, activity_per_week=?, kind=?, is_member=?, "
            "can_send_links=?, can_send_media=?, audience=?, language=?, official_status=?, promo_allowed=?, "
            "paid_promo=?, relevance=?, score=?, category=?, status=CASE WHEN status IN ('Paylaşıldı','Reddedildi') "
            "THEN status ELSE ? END, reason=?, analyzed_at=? WHERE id=?",
            (g.get("description"), g.get("rules_text"), g.get("members"), g.get("activity_per_week"), g.get("kind"),
             g.get("is_member"), g.get("can_send_links"), g.get("can_send_media"), a.audience, a.language,
             a.official_status, a.promo_allowed, a.paid_promo, a.relevance, a.score, a.category, a.status, a.reason,
             now_iso(), group_id),
        )
    return a.__dict__


def analysis_run(ctx: Context, limit: int = 15) -> dict:
    with ctx.db.read() as c:
        stale = (ctx.clock() - timedelta(days=30)).isoformat(timespec="seconds")
        ids = [r[0] for r in c.execute(
            "SELECT id FROM groups WHERE blacklisted=0 AND (analyzed_at IS NULL OR analyzed_at<?) "
            "ORDER BY analyzed_at IS NOT NULL, discovered_at LIMIT ?", (stale, limit))]
    done, errors = 0, []
    for gid in ids:
        try:
            analyze_group(ctx, gid)
            done += 1
        except (RateLimited, SecurityWarning):
            break
        except Exception as e:
            errors.append(f"#{gid}: {e}")
    gen = content_run(ctx)
    return {"analyzed": done, "errors": errors, **gen}


# ---------------- content ----------------
def _strategy(ctx: Context) -> dict:
    with ctx.db.read() as c:
        return {r["key"]: r["value"] for r in c.execute("SELECT key, value FROM strategy")}


def _next_slot(ctx: Context, s: dict, platform: str) -> str:
    tz = ZoneInfo(s["timezone"])
    now = ctx.clock()
    with ctx.db.read() as c:
        last = c.execute(
            "SELECT MAX(COALESCE(p.published_at, p.scheduled_for)) FROM posts p JOIN groups g ON g.id=p.group_id "
            "WHERE g.platform=? AND p.status IN ('scheduled','approved','published','dry_run')", (platform,)).fetchone()[0]
    t = max(now, (parse_iso(last) + timedelta(hours=s["min_hours_between_posts"])) if last else now)
    best = _strategy(ctx).get(f"best_hour:{platform}")
    start_h = int(s["work_hours"]["start"][:2])
    end_h = int(s["work_hours"]["end"][:2])
    local = t.astimezone(tz)
    if local.hour < start_h:
        local = local.replace(hour=int(best) if best and start_h <= int(best) < end_h else start_h, minute=5)
    elif local.hour >= end_h:
        local = (local + timedelta(days=1)).replace(hour=start_h, minute=5)
    return local.astimezone(timezone.utc).isoformat(timespec="seconds")


def choose_media(ctx: Context, s: dict, g: dict, lang: str, seed: int = 0) -> str | None:
    if g.get("can_send_media") == 0 or media.format_for(s, g["platform"]) == "none":
        return None
    if ctx.brain is not None and ctx.brain.uses("media"):
        picked = ctx.brain.choose_media(g, lang, media.format_for(s, g["platform"]),
                                        media.candidates(s, g["platform"], lang))
        if picked is not None:
            return picked or None  # "" = the AI chose no media
    return media.pick(s, g["platform"], lang, g.get("audience"), seed=seed)


def create_post_for_group(ctx: Context, group_id: int, seed_offset: int = 0) -> int:
    s = ctx.settings.all()
    with ctx.db.read() as c:
        g = row_to_dict(c.execute("SELECT * FROM groups WHERE id=?", (group_id,)).fetchone())
        previous = [r[0] for r in c.execute("SELECT text FROM posts WHERE status NOT IN ('rejected')")]
    if g["category"] not in ("A", "B") or g["blacklisted"]:
        raise ValueError("Bu grup için paylaşım hazırlanmaz (C kategorisi / kara liste)")
    out = content.generate(g, s, previous, _strategy(ctx), seed_offset, brain=ctx.brain)
    media_path = choose_media(ctx, s, g, out["language"], seed=group_id + seed_offset)
    adapter = ctx.adapters.get(g["platform"])
    need = requires_approval(g, s)
    if need:
        status, sched = "pending_approval", None
    elif adapter is None or not adapter.supports_auto_post or g.get("is_member") == 0:
        status, sched = "manual_queue", None
    else:
        status, sched = "scheduled", _next_slot(ctx, s, g["platform"])
    ts = now_iso()
    with ctx.db.tx() as c:
        cur = c.execute(
            "INSERT INTO posts(group_id, text, content_hash, media_path, language, audience, template_key, generator, "
            "status, requires_approval, scheduled_for, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (group_id, out["text"], content.content_hash(out["text"], media_path), media_path, out["language"],
             g.get("audience"), out["template_key"], out["generator"], status, int(need), sched, ts, ts))
        c.execute("UPDATE groups SET status=? WHERE id=? AND status NOT IN ('Paylaşıldı')",
                  ({"pending_approval": "Onay bekliyor", "manual_queue": "Paylaşıma hazır",
                    "scheduled": "Paylaşıma hazır"}[status], group_id))
        pid = cur.lastrowid
    if status == "pending_approval":
        notify(ctx.db, "approval", f"Onay bekleyen paylaşım #{pid}: {g['name']}", g["platform"], s)
    return pid


def content_run(ctx: Context, limit: int = 10) -> dict:
    s = ctx.settings.all()
    cutoff = (ctx.clock() - timedelta(days=s["cooldown_days"])).isoformat(timespec="seconds")
    done = ("published", "dry_run") if s["dry_run"] else ("published",)
    with ctx.db.read() as c:
        ids = [r[0] for r in c.execute(
            f"""SELECT g.id FROM groups g WHERE g.category IN ('A','B') AND g.blacklisted=0
                AND g.analyzed_at IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM posts p WHERE p.group_id=g.id AND
                    (p.status IN ({','.join('?' * len(ACTIVE_POST_STATES))})
                     OR (p.status IN ({','.join('?' * len(done))}) AND p.published_at>=?)))
                ORDER BY g.score DESC LIMIT ?""", (*ACTIVE_POST_STATES, *done, cutoff, limit))]
    made, errors = 0, []
    for gid in ids:
        try:
            create_post_for_group(ctx, gid)
            made += 1
        except Exception as e:
            errors.append(f"#{gid}: {e}")
    return {"posts_created": made, "content_errors": errors}


# ---------------- publishing ----------------
def _pause_platform(ctx: Context, platform: str, seconds: int, reason: str) -> None:
    until = (ctx.clock() + timedelta(seconds=max(seconds, 60) + 60)).isoformat(timespec="seconds")
    with ctx.db.tx() as c:
        c.execute("INSERT INTO platform_state(platform, paused_until, reason) VALUES (?,?,?) "
                  "ON CONFLICT(platform) DO UPDATE SET paused_until=excluded.paused_until, reason=excluded.reason",
                  (platform, until, reason))
    notify(ctx.db, "security", f"{platform}: hız sınırı, {until} tarihine kadar duraklatıldı ({reason})", platform,
           ctx.settings.all())


def _stop_platform(ctx: Context, platform: str, reason: str) -> None:
    with ctx.db.tx() as c:
        c.execute("INSERT INTO platform_state(platform, stopped, reason) VALUES (?,1,?) "
                  "ON CONFLICT(platform) DO UPDATE SET stopped=1, reason=excluded.reason", (platform, reason))
    notify(ctx.db, "security", f"{platform} otomasyonu DURDURULDU: {reason}. Panelden kontrol edip yeniden başlatın.",
           platform, ctx.settings.all())


def _platform_blocked(ctx: Context, platform: str) -> bool:
    with ctx.db.read() as c:
        st = c.execute("SELECT * FROM platform_state WHERE platform=?", (platform,)).fetchone()
    if not st:
        return False
    return bool(st["stopped"]) or bool(st["paused_until"] and parse_iso(st["paused_until"]) > ctx.clock())


def publish_post(ctx: Context, post_id: int) -> dict:
    s = ctx.settings.all()
    now = ctx.clock()
    denied: Denied | None = None
    with ctx.db.tx() as c:
        post = row_to_dict(c.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone())
        if post is None:
            raise Denied("Gönderi bulunamadı")
        if post["status"] not in ("approved", "scheduled"):
            raise Denied(f"Gönderi yayımlanabilir durumda değil ({post['status']})")
        group = row_to_dict(c.execute("SELECT * FROM groups WHERE id=?", (post["group_id"],)).fetchone())
        adapter = ctx.adapters.get(group["platform"])
        try:
            authorize(c, post, group, s, adapter, now)
        except Denied as d:
            denied = d
            if d.to_manual:
                c.execute("UPDATE posts SET status='manual_queue', error=?, updated_at=? WHERE id=?",
                          (d.reason, now_iso(), post_id))
            elif d.retry:
                c.execute("UPDATE posts SET error=?, updated_at=? WHERE id=?", (d.reason, now_iso(), post_id))
            elif post["status"] == "scheduled":
                c.execute("UPDATE posts SET status='blocked', error=?, updated_at=? WHERE id=?",
                          (d.reason, now_iso(), post_id))
            else:
                c.execute("UPDATE posts SET error=?, updated_at=? WHERE id=?", (d.reason, now_iso(), post_id))
        if denied is None and group.get("is_member") == 0 and hasattr(adapter, "join") and not s["dry_run"] \
                and (s.get("auto_join") or {}).get("enabled"):
            joins = recent_joins(c, group["platform"], now)
            if len(joins) >= join_cap(s):  # the agent would only find out it cannot join: do not start it
                denied = Denied(_join_wait_msg(joins, join_cap(s), s), retry=True)
                c.execute("UPDATE posts SET error=?, updated_at=? WHERE id=?", (denied.reason, now_iso(), post_id))
        if denied is None:
            claimed = c.execute("UPDATE posts SET status='publishing', updated_at=? WHERE id=? AND status=?",
                                (now_iso(), post_id, post["status"])).rowcount
            if claimed != 1:
                denied = Denied("Gönderi başka bir işlem tarafından alındı", retry=True)
    if denied:
        if denied.retry or denied.to_manual:
            activity_waiting(ctx, post_id, group, ("Sırada: " if denied.retry else "Manuel kuyruğa alındı: ")
                             + denied.reason)
        raise denied

    prev_status = post["status"]
    aid = None if s["dry_run"] else activity_start(ctx, "publish", post_id, group, "Paylaşım başlıyor")
    if aid:
        _watch(ctx, adapter, aid)
    final = {"status": "published", "dry_run": 0, "message_id": None, "url": None, "error": None}
    for attempt in range(2):
        try:
            if s["dry_run"]:
                final.update(status="dry_run", dry_run=1, message_id="dry-run")
            else:
                res: PublishResult = adapter.publish(group, post["text"], post["media_path"])
                final.update(message_id=res.message_id, url=res.url)
        except NotMember as e:
            outcome, msg = _auto_join(ctx, s, group, adapter, str(e))
            if outcome == "retry" and attempt == 0:
                if aid:
                    activity_step(ctx, aid, "Gruba katıldı, şimdi paylaşıyor")
                continue  # joined: post right away
            final.update(status={"wait": prev_status, "failed": "failed"}.get(outcome, "manual_queue"), error=msg)
        except RateLimited as e:
            _pause_platform(ctx, group["platform"], e.seconds, str(e))
            final.update(status=prev_status, error=str(e))
        except SecurityWarning as e:
            _stop_platform(ctx, group["platform"], str(e))
            final.update(status="failed", error=str(e))
        except (NotAllowed, ManualOnly) as e:
            final.update(status="manual_queue", error=str(e))
        except Exception as e:
            final.update(status="failed", error=f"{type(e).__name__}: {e}")
            notify(ctx.db, "failure", f"Paylaşım #{post_id} başarısız: {e}", group["platform"], s)
        break

    with ctx.db.tx() as c:
        published = final["status"] in ("published", "dry_run")
        c.execute(
            "UPDATE posts SET status=?, dry_run=?, platform_message_id=?, post_url=?, error=?, "
            "published_at=CASE WHEN ? THEN ? ELSE published_at END, updated_at=? WHERE id=?",
            (final["status"], final["dry_run"], final["message_id"], final["url"], final["error"], published,
             now.isoformat(timespec="seconds"), now_iso(), post_id))
        if published:
            c.execute("UPDATE groups SET status=? WHERE id=?",
                      ("Paylaşıldı" if final["status"] == "published" else "Paylaşıldı (deneme)", group["id"]))
    if aid:
        if hasattr(adapter, "on_step"):
            adapter.on_step = None
        st = final["status"]
        if st == "published":
            pend = final["message_id"] == "agent-pending"
            activity_end(ctx, aid, "pending_review" if pend else "success",
                         "Paylaşıldı, grup yöneticisinin onayını bekliyor" if pend else "Paylaşıldı", final["url"])
        elif st == "manual_queue":
            activity_end(ctx, aid, "manual", final["error"] or "Manuel kuyruğa alındı")
        elif st == "failed":
            activity_end(ctx, aid, "error", final["error"] or "Paylaşılamadı")
        else:
            activity_end(ctx, aid, "waiting", final["error"] or "Sırada")
    return final


def _join_wait_msg(joins: list[datetime], cap: int, s: dict) -> str:
    free = (joins[len(joins) - cap] + timedelta(hours=24)).astimezone(ZoneInfo(s["timezone"]))
    return f"Gruba katılım sınırı dolu ({len(joins)}/{cap}, 24 saatte); yeni katılım {free:%d.%m %H:%M} sonrasında"


def join_cap(s: dict) -> int:
    return min((s.get("auto_join") or {}).get("daily_max", 3), MAX_JOINS_PER_DAY_HARD)


def recent_joins(c, platform: str, now: datetime) -> list[datetime]:
    """Times the agent joined (or asked to join) a group on this platform in the last 24 hours."""
    since = (now - timedelta(hours=24)).isoformat(timespec="seconds")
    return sorted(parse_iso(r[0]) for r in c.execute(
        "SELECT join_requested_at FROM groups WHERE platform=? AND join_requested_at>=? AND join_status IN "
        "('joined','pending')", (platform, since)))


def _auto_join(ctx: Context, s: dict, group: dict, adapter, why: str) -> tuple[str, str]:
    """The account is not a member. If auto-join is on, the agent joins (honest answers only, daily cap).
    Returns ("retry" | "wait" | "manual" | "failed", message)."""
    aj = s.get("auto_join", {})
    if not (aj.get("enabled") and hasattr(adapter, "join")):
        return "manual", why
    now = ctx.clock()
    with ctx.db.tx() as c:  # the agent saw it: the account is not a member (lets later runs skip the agent)
        c.execute("UPDATE groups SET is_member=0 WHERE id=?", (group["id"],))
        joins = recent_joins(c, group["platform"], now)
    cap = join_cap(s)
    if len(joins) >= cap:
        return "wait", _join_wait_msg(joins, cap, s)
    if hasattr(adapter, "on_step") and adapter.on_step:
        adapter.on_step("Gruba katılıyor")
    try:
        res = adapter.join(group, aj["profile"])
    except SecurityWarning as e:
        _stop_platform(ctx, group["platform"], str(e))
        return "failed", str(e)
    except RateLimited as e:
        _pause_platform(ctx, group["platform"], e.seconds, str(e))
        return "wait", str(e)
    except (PlatformError, NotAllowed) as e:
        return "manual", f"Otomatik katılım yapılamadı: {e}"
    status, note = res.get("status"), res.get("note") or ""
    member = status in ("joined", "already_member")
    with ctx.db.tx() as c:
        c.execute("UPDATE groups SET join_status=?, join_requested_at=?, join_note=?, "
                  "is_member=CASE WHEN ? THEN 1 ELSE is_member END WHERE id=?",
                  (status, now.isoformat(timespec="seconds"), note[:300], member, group["id"]))
    if member:
        notify(ctx.db, "info", f"Ajan gruba katıldı: {group['name']}", group["platform"], s)
        return "retry", note
    if status == "pending":
        notify(ctx.db, "info", f"Üyelik isteği gönderildi: {group['name']}", group["platform"], s)
        return "wait", f"Üyelik isteği gönderildi, yönetici onayı bekleniyor. {note}".strip()
    if status in ("rules_forbid", "questions_unanswerable"):
        label = {"rules_forbid": "Grup kuralları tanıtıma izin vermiyor",
                 "questions_unanswerable": "Üyelik soruları doğru bilgiyle cevaplanamadı"}[status]
        return "manual", f"{label}: {note}"
    return "manual", f"Otomatik katılım yapılamadı ({status}): {note}"


def queue_run(ctx: Context, limit: int = 5) -> dict:
    """Goes through every due post; `limit` caps real publish attempts, not posts looked at, so posts that
    have to wait (interval, missing login) never keep the ones behind them from being tried."""
    now = ctx.clock().isoformat(timespec="seconds")
    with ctx.db.read() as c:
        ids = [r[0] for r in c.execute(
            "SELECT id FROM posts WHERE status IN ('approved','scheduled') AND (scheduled_for IS NULL OR scheduled_for<=?) "
            "ORDER BY scheduled_for", (now,))]
    results = {"published": 0, "dry_run": 0, "deferred": 0, "blocked": 0, "manual": 0, "failed": 0}
    for pid in ids:
        if results["published"] + results["dry_run"] + results["failed"] >= limit:
            break
        try:
            r = publish_post(ctx, pid)
            key = {"published": "published", "dry_run": "dry_run", "manual_queue": "manual",
                   "approved": "deferred", "scheduled": "deferred"}.get(r["status"], "failed")
            results[key] += 1
        except Denied as d:
            results["deferred" if d.retry else ("manual" if d.to_manual else "blocked")] += 1
    return results


# ---------------- engagement + learning ----------------
def engagement_run(ctx: Context) -> dict:
    with ctx.db.read() as c:
        rows = [row_to_dict(r) for r in c.execute(
            "SELECT p.*, g.platform, g.external_id FROM posts p JOIN groups g ON g.id=p.group_id "
            "WHERE p.status='published' AND p.platform_message_id IS NOT NULL")]
    updated = 0
    for r in rows:
        adapter = ctx.adapters.get(r["platform"])
        if not (adapter and adapter.supports_engagement and adapter.is_configured()) or _platform_blocked(ctx, r["platform"]):
            continue
        try:
            e = adapter.fetch_engagement({"external_id": r["external_id"]}, r)
        except RateLimited as ex:
            _pause_platform(ctx, r["platform"], ex.seconds, str(ex))
            break
        except PlatformError:
            continue
        with ctx.db.tx() as c:
            c.execute("INSERT INTO engagement(post_id, views, reactions, replies, at) VALUES (?,?,?,?,?)",
                      (r["id"], e.views, e.reactions, e.replies, now_iso()))
        updated += 1
    links = link_check_run(ctx)
    learn(ctx)
    return {"engagement_updated": updated, **links}


def link_check_run(ctx: Context, limit: int = 3) -> dict:
    """Posts made through the browser agent without a link (e.g. waiting for the group admin):
    the agent looks the post up read-only and stores its permalink. At most every 6 h per post, 14 days."""
    s = ctx.settings.all()
    now = ctx.clock()
    since = (now - timedelta(days=14)).isoformat(timespec="seconds")
    with ctx.db.read() as c:
        rows = [row_to_dict(r) for r in c.execute(
            "SELECT p.*, g.platform, g.url group_url, g.name group_name FROM posts p JOIN groups g ON g.id=p.group_id "
            "WHERE p.status='published' AND p.post_url IS NULL AND p.platform_message_id IN ('agent','agent-pending') "
            "AND p.published_at>=? ORDER BY p.published_at", (since,))]
        checked = {r["key"]: r["value"] for r in c.execute("SELECT key, value FROM strategy WHERE key LIKE 'link_check:%'")}
    found = pending = declined = 0
    done = 0
    for r in rows:
        if done >= limit:
            break
        adapter = ctx.adapters.get(r["platform"])
        if not hasattr(adapter, "find_post") or not adapter.supports_auto_post or s["dry_run"]:
            continue
        if _platform_blocked(ctx, r["platform"]):
            continue
        last = parse_iso(checked.get(f"link_check:{r['id']}", "") or "")
        if last and now - last < timedelta(hours=6):
            continue
        done += 1
        with ctx.db.tx() as c:
            c.execute("INSERT INTO strategy(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
                      "value=excluded.value, updated_at=excluded.updated_at",
                      (f"link_check:{r['id']}", now.isoformat(timespec="seconds"), now_iso()))
        aid = activity_start(ctx, "link", r["id"], {"name": r["group_name"], "platform": r["platform"]},
                             "Gönderinin bağlantısını arıyor")
        _watch(ctx, adapter, aid)
        try:
            res = adapter.find_post({"url": r["group_url"], "name": r["group_name"]}, r)
        except SecurityWarning as e:
            _stop_platform(ctx, r["platform"], str(e))
            activity_end(ctx, aid, "error", str(e))
            break
        except Exception as e:  # noqa: BLE001
            activity_end(ctx, aid, "error", str(e))
            if isinstance(e, RateLimited):
                _pause_platform(ctx, r["platform"], e.seconds, str(e))
                break
            continue
        finally:
            if hasattr(adapter, "on_step"):
                adapter.on_step = None
        st0 = res.get("status")
        activity_end(ctx, aid, {"found": "success", "still_pending": "pending_review", "declined": "error"}.get(st0, "error"),
                     {"found": "Bağlantı bulundu", "still_pending": "Hâlâ yönetici onayında",
                      "declined": "Yönetici onaylamadı"}.get(st0, res.get("note") or "Bulunamadı"), res.get("url"))
        st = st0
        with ctx.db.tx() as c:
            if st == "found" and res.get("url"):
                c.execute("UPDATE posts SET post_url=?, platform_message_id='agent', updated_at=? WHERE id=?",
                          (res["url"], now_iso(), r["id"]))
                found += 1
            elif st == "still_pending":
                pending += 1
            elif st == "declined":
                c.execute("UPDATE posts SET status='failed', error=?, updated_at=? WHERE id=?",
                          ("Grup yöneticisi gönderiyi onaylamadı ya da kaldırdı. " + (res.get("note") or ""), now_iso(),
                           r["id"]))
                declined += 1
        if st == "declined":
            notify(ctx.db, "failure", f"Gönderi #{r['id']} grup yöneticisi tarafından onaylanmadı: {r['group_name']}",
                   r["platform"], s)
    return {"links_found": found, "links_pending": pending, "links_declined": declined}


def latest_engagement(c) -> dict[int, dict]:
    out = {}
    for r in c.execute("SELECT e.* FROM engagement e JOIN (SELECT post_id, MAX(id) mid FROM engagement GROUP BY post_id) x "
                       "ON x.mid=e.id"):
        out[r["post_id"]] = dict(r)
    return out


def learn(ctx: Context) -> dict:
    """Learns ONLY content/timing preferences from measured engagement. It writes to the strategy
    table and has no access to settings, approval or limits."""
    s = ctx.settings.all()
    tz = ZoneInfo(s["timezone"])
    with ctx.db.read() as c:
        eng = latest_engagement(c)
        posts = [row_to_dict(r) for r in c.execute(
            "SELECT p.*, g.platform FROM posts p JOIN groups g ON g.id=p.group_id WHERE p.status='published'")]
    def score(p):
        e = eng.get(p["id"])
        return None if not e else (e.get("reactions") or 0) * 2 + (e.get("replies") or 0) * 3
    stats: dict[str, list[float]] = {}
    for p in posts:
        sc = score(p)
        if sc is None:
            continue
        key = p["template_key"] or ""
        if key.startswith("tpl:"):
            _, lang, aud, _intro, hook = key.split(":")
            stats.setdefault(f"hook:{lang}:{aud}|{hook[1:]}", []).append(sc)
        hour = parse_iso(p["published_at"]).astimezone(tz).hour
        stats.setdefault(f"best_hour:{p['platform']}|{hour}", []).append(sc)
    best: dict[str, tuple[float, str]] = {}
    for k, vals in stats.items():
        if len(vals) < 2:  # not enough evidence
            continue
        base, val = k.split("|")
        avg = sum(vals) / len(vals)
        if base not in best or avg > best[base][0]:
            best[base] = (avg, val)
    with ctx.db.tx() as c:
        for base, (_, val) in best.items():
            c.execute("INSERT INTO strategy(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
                      "value=excluded.value, updated_at=excluded.updated_at", (base, val, now_iso()))
    return {k: v[1] for k, v in best.items()}


# ---------------- reports ----------------
def report_run(ctx: Context) -> str:
    s = ctx.settings.all()
    tz = ZoneInfo(s["timezone"])
    now = ctx.clock()
    local = now.astimezone(tz)
    day = local.date().isoformat()
    # the report covers the calendar day it is named after (local midnight until now), not a rolling 24 hours
    since = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat(timespec="seconds")
    with ctx.db.read() as c:
        q = lambda sql, *a: c.execute(sql, a).fetchone()[0]
        new_groups = q("SELECT COUNT(*) FROM groups WHERE discovered_at>=?", since)
        analyzed = q("SELECT COUNT(*) FROM groups WHERE analyzed_at>=?", since)
        total = q("SELECT COUNT(*) FROM groups")
        published = q("SELECT COUNT(*) FROM posts WHERE status='published' AND published_at>=?", since)
        dry = q("SELECT COUNT(*) FROM posts WHERE status='dry_run' AND published_at>=?", since)
        pending = q("SELECT COUNT(*) FROM posts WHERE status='pending_approval'")
        manual = q("SELECT COUNT(*) FROM posts WHERE status='manual_queue'")
        failed = q("SELECT COUNT(*) FROM posts WHERE status IN ('failed','blocked') AND updated_at>=?", since)
        spent = q("SELECT COALESCE(SUM(amount_tl),0) FROM spend")
        notes = [r["message"] for r in c.execute(
            "SELECT message FROM notifications WHERE created_at>=? AND level IN ('security','failure')", (since,))]
        posted = [dict(r) for r in c.execute(
            "SELECT p.id, g.name, g.platform, p.post_url FROM posts p JOIN groups g ON g.id=p.group_id "
            "WHERE p.status='published' AND p.published_at>=? ORDER BY p.published_at", (since,))]
        waiting = q("SELECT COUNT(*) FROM posts WHERE status IN ('approved','scheduled')")
        open_issues = []
        for r in c.execute("SELECT * FROM platform_state"):
            if r["stopped"]:
                open_issues.append(f"{r['platform']} otomasyonu durdurulmuş: {r['reason'] or ''}".strip())
            elif r["paused_until"] and r["paused_until"] > now.isoformat(timespec="seconds"):
                open_issues.append(f"{r['platform']} geçici olarak duraklatılmış: {r['reason'] or ''}".strip())
        eng = latest_engagement(c)
        top = []
        for r in c.execute("SELECT p.id, p.template_key, g.name, g.platform FROM posts p JOIN groups g ON g.id=p.group_id "
                           "WHERE p.status='published'"):
            e = eng.get(r["id"])
            if e:
                top.append(((e.get("reactions") or 0) + (e.get("replies") or 0), r["name"], r["platform"], r["template_key"]))
    top.sort(reverse=True)
    lines = [f"# Günlük rapor: {day}", "", f"**Toplam harcama: {spent:.0f} TL**", "",
             "## Bugün (00:00'dan beri)",
             f"- Yeni bulunan grup: {new_groups}", f"- Analiz edilen grup: {analyzed}",
             f"- Gerçek paylaşım: {published}", f"- Deneme (dry run) paylaşımı: {dry}",
             f"- Başarısız/engellenen: {failed}", "",
             "## Şu anki durum",
             f"- Toplam grup: {total}", f"- Onay bekleyen: {pending}", f"- Onaylı, paylaşım sırasında: {waiting}",
             f"- Manuel kuyrukta: {manual}", "",
             "## Bugün paylaşılanlar"]
    lines += [f"- #{x['id']} {x['name']} ({x['platform']})" + (f" — {x['post_url']}" if x["post_url"] else "")
              for x in posted] or ["- Bugün paylaşım yapılmadı."]
    lines += ["", "## En çok etkileşim alanlar"]
    lines += [f"- {n} ({p}) — etkileşim {sc}, şablon {t}" for sc, n, p, t in top[:5]] or ["- Ölçülebilir etkileşim verisi yok."]
    lines += ["", "## Şu an açık sorunlar"] + ([f"- {m}" for m in open_issues] or ["- Yok"])
    lines += ["", "## Bugün yaşanan sorunlar"] + ([f"- {m}" for m in notes] or ["- Yok"])
    if ctx.brain is not None and ctx.brain.uses("daily_analysis"):
        with ctx.db.read() as c:
            by_cat = dict(c.execute("SELECT category, COUNT(*) FROM groups GROUP BY category").fetchall())
            by_plat = dict(c.execute("SELECT g.platform, COUNT(*) FROM posts p JOIN groups g ON g.id=p.group_id "
                                     "WHERE p.status='published' GROUP BY g.platform").fetchall())
            by_media = dict(c.execute("SELECT CASE WHEN media_path IS NULL THEN 'yok' WHEN lower(media_path) LIKE "
                                      "'%.mp4' OR lower(media_path) LIKE '%.mov' THEN 'video' ELSE 'gorsel' END k, "
                                      "COUNT(*) FROM posts WHERE status='published' GROUP BY k").fetchall())
        facts = {"day": day, "new_groups": new_groups, "analyzed": analyzed, "total_groups": total,
                 "published_last_24h": published, "dry_run_last_24h": dry, "pending_approval": pending,
                 "manual_queue": manual, "failed_last_24h": failed, "spent_tl": spent,
                 "groups_by_category": by_cat, "published_by_platform_all_time": by_plat,
                 "published_by_media_all_time": by_media,
                 "top_posts_by_measured_engagement": [{"engagement": sc, "group": n, "platform": p, "style": t}
                                                      for sc, n, p, t in top[:10]],
                 "problems": notes[:10], "learned_strategy": _strategy(ctx)}
        analysis = ctx.brain.daily_analysis(facts)
        lines += ["", "## Yapay zekâ analizi", "", analysis or "- Yapay zekâ analizi bugün alınamadı (kapalı, limit ya da hata)."]
    text = "\n".join(lines) + "\n"
    Path(ctx.reports_dir).mkdir(parents=True, exist_ok=True)
    (Path(ctx.reports_dir) / f"{day}.md").write_text(text, encoding="utf-8")
    notify(ctx.db, "report", f"Günlük rapor hazır: {published} paylaşım, {pending} onay bekliyor, harcama {spent:.0f} TL",
           None, s)
    return text


# ---------------- import ----------------
def import_csv(ctx: Context, path: str) -> dict:
    """Imports import/topluluklar.csv (or any CSV with the same columns)."""
    added = skipped = 0
    with open(path, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            platform = (row.get("platform") or "").strip().lower()
            url = (row.get("baglanti") or "").strip()
            if platform not in ctx.adapters or not url:
                skipped += 1
                continue
            ext = url.rstrip("/").split("/")[-1].lstrip("@").lower()
            members = row.get("uye_sayisi") or ""
            cand = Candidate(platform=platform, external_id=ext, name=row.get("grup_adi") or ext, url=url,
                             members=int(members) if members.isdigit() else None,
                             language=(row.get("dil") or "tr").lower()[:2], description=row.get("hedef_kitle"))
            if upsert_candidate(ctx, cand, "csv"):
                added += 1
                st = row.get("paylasim_durumu") or ""
                if st.startswith("Paylaşıldı"):
                    with ctx.db.tx() as c:
                        c.execute("UPDATE groups SET status='Paylaşıldı', notes=? WHERE platform=? AND external_id=?",
                                  (row.get("notlar"), platform, ext))
                        gid = c.execute("SELECT id FROM groups WHERE platform=? AND external_id=?",
                                        (platform, ext)).fetchone()[0]
                        ts = (row.get("paylasim_tarihi") or now_iso()[:10]) + "T09:00:00+00:00"
                        c.execute("INSERT INTO posts(group_id, text, content_hash, status, requires_approval, published_at,"
                                  " generator, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                                  (gid, "(elle paylaşıldı, metin kayıtlı değil)", f"manual-{gid}", "published", 0, ts,
                                   "manual", ts, ts))
                elif row.get("kategori") in ("B", "C"):
                    k = row["kategori"]
                    with ctx.db.tx() as c:
                        c.execute("UPDATE groups SET manual_category=?, category=?, notes=?, "
                                  "official_status=CASE WHEN ?='B' THEN 'belirsiz' ELSE official_status END "
                                  "WHERE platform=? AND external_id=?",
                                  (k, k, row.get("notlar"), k, platform, ext))
            else:
                skipped += 1
    return {"added": added, "skipped": skipped}


# ---------------- when will queued posts go out ----------------
def estimate_times(ctx: Context, next_queue_run: datetime | None = None) -> dict[int, dict]:
    """Best-effort forecast for approved/scheduled posts: the first queue run at which the guard's time rules
    (work hours, total and per-platform daily/weekly caps, gaps) would let each one through, in queue order.
    Blockers that need the user (login, account name, emergency stop) give no time but a reason instead."""
    from .guard import done_states, in_work_hours
    from .settings import BROWSER_LIMITS_HARD, MAX_DAILY_POSTS_HARD
    s = ctx.settings.all()
    tz = ZoneInfo(s["timezone"])
    now = ctx.clock()
    counted = tuple(x for x in done_states(s) if x != "publishing")
    marks = ",".join("?" * len(counted))
    with ctx.db.read() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT p.id, p.scheduled_for, g.platform, g.is_member FROM posts p JOIN groups g ON g.id=p.group_id "
            "WHERE p.status IN ('approved','scheduled') ORDER BY p.scheduled_for")]
        done = [(r[0], parse_iso(r[1]), r[2] != "agent-pending") for r in c.execute(
            f"SELECT g.platform, p.published_at, p.platform_message_id FROM posts p JOIN groups g ON g.id=p.group_id "
            f"WHERE p.status IN ({marks}) AND p.published_at IS NOT NULL", counted)]
        joins = {p: recent_joins(c, p, now) for p in {r["platform"] for r in rows}}
    jcap = join_cap(s)
    must_join = lambda r, a: r["is_member"] == 0 and hasattr(a, "join") and (s.get("auto_join") or {}).get("enabled")
    step = timedelta(hours=float(s["queue_interval_hours"]))
    first_run = next_queue_run or now
    ws, we = (time_of(s["work_hours"]["start"]), time_of(s["work_hours"]["end"]))

    def to_run(t: datetime) -> datetime:          # first queue run at or after t
        if t <= first_run:
            return first_run
        k = -(-(t - first_run) // step)
        return first_run + k * step

    def to_work(t: datetime) -> datetime:          # move t into work hours
        loc = t.astimezone(tz)
        if loc.time() < ws:
            return datetime.combine(loc.date(), ws, tzinfo=tz).astimezone(timezone.utc)
        if loc.time() > we:
            return datetime.combine(loc.date() + timedelta(days=1), ws, tzinfo=tz).astimezone(timezone.utc)
        return t

    def day_of(t: datetime):
        return t.astimezone(tz).date()

    out: dict[int, dict] = {}
    if s["emergency_stop"]:
        return {r["id"]: {"eta": None, "why": "Acil durdurma açık"} for r in rows}
    total_cap = min(s["daily_post_limit"], MAX_DAILY_POSTS_HARD)
    for r in rows:
        plat = r["platform"]
        adapter = ctx.adapters.get(plat)
        if adapter is None or not getattr(adapter, "supports_auto_post", False):
            out[r["id"]] = {"eta": None, "why": "Bu platform elle paylaşılıyor (manuel kuyruğa düşer)"}
            continue
        if not adapter.is_configured() and not s["dry_run"]:
            out[r["id"]] = {"eta": None, "why": f"{plat} bağlanınca paylaşılır"}
            continue
        if hasattr(adapter, "join") and not s["dry_run"] and \
                not ((s.get("browser_agent") or {}).get("identities") or {}).get(plat, "").strip():
            out[r["id"]] = {"eta": None, "why": "Ayarlar'da paylaşan hesap adı yazılınca paylaşılır"}
            continue
        plim = (s.get("platform_limits") or {}).get(plat)
        gap = float(s["min_hours_between_posts"])
        d_cap = w_cap = None
        if plim:
            gap = max(gap, plim["min_hours"], BROWSER_LIMITS_HARD["min_hours_floor"])
            d_cap = min(plim["daily"], BROWSER_LIMITS_HARD["daily_max"])
            w_cap = min(plim["weekly"], BROWSER_LIMITS_HARD["weekly_max"])
        t = max(now, parse_iso(r["scheduled_for"]) or now)
        for _ in range(60):
            mine = [x for p, x, k in done if p == plat and k]  # posts in admin review: no cap, no gap
            last = max(mine, default=None)
            if last and t < last + timedelta(hours=gap):
                t = last + timedelta(hours=gap)
            t = to_run(to_work(t))
            if not in_work_hours(t, s):
                t = to_work(t + timedelta(minutes=1))
                continue
            d = day_of(t)
            if sum(1 for _, x, k in done if k and day_of(x) == d) >= total_cap or \
                    (d_cap is not None and sum(1 for x in mine if day_of(x) == d) >= d_cap):
                t = datetime.combine(d + timedelta(days=1), ws, tzinfo=tz).astimezone(timezone.utc)
                continue
            if w_cap is not None and sum(1 for x in mine if t - timedelta(days=7) <= x <= t) >= w_cap:
                t = min(x for x in mine if t - timedelta(days=7) <= x) + timedelta(days=7, minutes=1)
                continue
            if must_join(r, adapter):
                win = [j for j in joins[plat] if t - timedelta(hours=24) < j <= t]
                if len(win) >= jcap:  # wait for a join slot to free up
                    t = min(win) + timedelta(hours=24, minutes=1)
                    continue
            break
        else:
            out[r["id"]] = {"eta": None, "why": "Sınırlar yüzünden bir hafta içinde yer yok"}
            continue
        done.append((plat, t, True))
        if must_join(r, adapter):
            joins[plat].append(t)  # a future post may be published at once: count it to be safe
        out[r["id"]] = {"eta": t.isoformat(timespec="minutes"), "why": "tahmini"}
    return out


def time_of(hhmm: str):
    from datetime import time as _t
    return _t.fromisoformat(hhmm)
