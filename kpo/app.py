"""FastAPI backend + admin panel. Run: python -m kpo
(No `from __future__ import annotations` here: FastAPI must see the request-body classes.)"""
import logging
import secrets
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

from . import content, media, pipeline
from .ai_agent import AgentBrain
from .config import load_env
from .db import DB, now_iso, parse_iso, row_to_dict
from .guard import Denied, requires_approval
from .platforms import build_adapters
from .platforms.base import Candidate
from .scheduler import JOBS, Scheduler, run_job
from .settings import PLATFORMS, Settings, SettingsError

log = logging.getLogger("kpo")
STATIC = Path(__file__).parent / "static"


def create_app(ctx: pipeline.Context | None = None, admin_token: str | None = None, start_scheduler: bool = True) -> FastAPI:
    if ctx is None:
        cfg = load_env()
        db = DB(cfg["db_path"])
        settings = Settings(db)
        brain = AgentBrain(settings.all, db, Path(cfg["data_dir"]) / "agent_workdir")
        ctx = pipeline.Context(db=db, settings=settings, adapters=build_adapters(cfg["data_dir"], settings.all),
                               brain=brain,
                               reports_dir=cfg["reports_dir"])
        admin_token = cfg["admin_token"]
    csv_path = load_env()["import_csv"]
    state: dict = {"scheduler": None}

    @asynccontextmanager
    async def lifespan(_app):
        n = ctx.db.recover_after_restart()
        if n:
            log.warning("%d yarım kalmış paylaşım 'failed' olarak işaretlendi", n)
        if start_scheduler:
            state["scheduler"] = Scheduler(ctx)
            state["scheduler"].start()
        yield
        if state["scheduler"]:
            state["scheduler"].shutdown()

    app = FastAPI(title="Kıvılcım Pazarlama Otomasyonu", lifespan=lifespan)

    def auth(x_admin_token: str | None = Header(default=None), token: str | None = Query(default=None)):
        supplied = x_admin_token or token or ""
        if not secrets.compare_digest(supplied, admin_token or ""):
            raise HTTPException(401, "Yönetici anahtarı gerekli")

    def one(sql, *a):
        with ctx.db.read() as c:
            return row_to_dict(c.execute(sql, a).fetchone())

    def many(sql, *a):
        with ctx.db.read() as c:
            return [dict(r) for r in c.execute(sql, a)]

    def get_post(pid: int) -> dict:
        p = one("SELECT * FROM posts WHERE id=?", pid)
        if not p:
            raise HTTPException(404, "Gönderi yok")
        return p

    def log_action(c, pid, action, chash=None, note=None):
        c.execute("INSERT INTO approvals(post_id, action, actor, content_hash, note, at) VALUES (?,?,?,?,?,?)",
                  (pid, action, "panel", chash, note, now_iso()))

    # ---------- panel ----------
    @app.get("/", response_class=HTMLResponse)
    def index():
        return (STATIC / "index.html").read_text(encoding="utf-8")

    @app.get("/health")
    def health():
        return {"ok": True}

    # ---------- dashboard ----------
    @app.get("/api/dashboard", dependencies=[Depends(auth)])
    def dashboard():
        s = ctx.settings.all()
        tz = ZoneInfo(s["timezone"])
        day_start = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        ds = day_start.isoformat(timespec="seconds")
        with ctx.db.read() as c:
            q = lambda sql, *a: c.execute(sql, a).fetchone()[0]
            cats = {r[0] or "?": r[1] for r in c.execute("SELECT category, COUNT(*) FROM groups GROUP BY category")}
            by_platform = {r[0]: r[1] for r in c.execute("SELECT platform, COUNT(*) FROM groups GROUP BY platform")}
            eng = pipeline.latest_engagement(c)
            data = {
                "groups_total": q("SELECT COUNT(*) FROM groups"),
                "groups_new_today": q("SELECT COUNT(*) FROM groups WHERE discovered_at>=?", ds),
                "categories": cats, "by_platform": by_platform,
                "pending_approval": q("SELECT COUNT(*) FROM posts WHERE status='pending_approval'"),
                "scheduled": q("SELECT COUNT(*) FROM posts WHERE status IN ('scheduled','approved')"),
                "manual_queue": q("SELECT COUNT(*) FROM posts WHERE status='manual_queue'"),
                "approved_waiting": q("SELECT COUNT(*) FROM posts WHERE status IN ('approved','publishing') "
                                      "OR (status='scheduled' AND approved_at IS NOT NULL)"),
                "published_today": q("SELECT COUNT(*) FROM posts WHERE status='published' AND published_at>=?", ds),
                "dry_run_today": q("SELECT COUNT(*) FROM posts WHERE status='dry_run' AND published_at>=?", ds),
                "published_total": q("SELECT COUNT(*) FROM posts WHERE status='published'"),
                "failed": q("SELECT COUNT(*) FROM posts WHERE status IN ('failed','blocked')"),
                "spent_tl": q("SELECT COALESCE(SUM(amount_tl),0) FROM spend"),
                "reactions_total": sum((e.get("reactions") or 0) for e in eng.values()),
                "replies_total": sum((e.get("replies") or 0) for e in eng.values()),
                "views_total": sum((e.get("views") or 0) for e in eng.values()),
                "platform_state": [dict(r) for r in c.execute("SELECT * FROM platform_state")],
                "unread_notifications": q("SELECT COUNT(*) FROM notifications WHERE read=0"),
                "last_runs": [dict(r) for r in c.execute(
                    "SELECT j.job, j.started_at, j.status, j.detail FROM job_runs j WHERE j.id=(SELECT MAX(id) "
                    "FROM job_runs x WHERE x.job=j.job)")],
            }
        data["mode"] = {"dry_run": s["dry_run"], "emergency_stop": s["emergency_stop"],
                        "auto_post_enabled": s["auto_post_enabled"]}
        data["agent"] = ctx.brain.status() if ctx.brain else None
        data["adapters"] = {n: {"configured": a.is_configured(), "auto_post": a.supports_auto_post,
                                "discovery": a.supports_discovery, "manual_reason": a.manual_reason}
                            for n, a in ctx.adapters.items()}
        data["jobs"] = state["scheduler"].jobs() if state["scheduler"] else []
        data["llm_available"] = content.ollama_available(s["llm"]) if s["llm"]["provider"] == "ollama" else None
        return data

    # ---------- groups ----------
    class GroupIn(BaseModel):
        platform: str
        url: str
        name: str
        members: int | None = None
        language: str | None = None
        description: str | None = None
        rules_text: str | None = None
        topic_id: int | None = None

    class GroupPatch(BaseModel):
        official_status: str | None = None
        category: str | None = None
        blacklisted: bool | None = None
        notes: str | None = None
        topic_id: int | None = None
        rules_text: str | None = None
        is_member: bool | None = None

    @app.get("/api/groups", dependencies=[Depends(auth)])
    def groups(category: str | None = None, platform: str | None = None, q: str | None = None):
        sql, args = "SELECT * FROM groups WHERE 1=1", []
        if category:
            sql += " AND category=?"; args.append(category)
        if platform:
            sql += " AND platform=?"; args.append(platform)
        if q:
            sql += " AND (name LIKE ? OR description LIKE ?)"; args += [f"%{q}%"] * 2
        return many(sql + " ORDER BY score DESC NULLS LAST, id DESC LIMIT 500", *args)

    @app.get("/api/ready", dependencies=[Depends(auth)])
    def ready():
        """Groups suitable for posting (A, and B = needs approval), with their latest post and cooldown state."""
        s = ctx.settings.all()
        cutoff = (datetime.now(timezone.utc) - timedelta(days=s["cooldown_days"])).isoformat(timespec="seconds")
        rows = many(
            "SELECT g.*, p.id post_id, p.status post_status, p.media_path post_media, p.post_url, "
            "(SELECT MAX(published_at) FROM posts x WHERE x.group_id=g.id AND x.status IN ('published','manual_done')) "
            "last_published FROM groups g LEFT JOIN posts p ON p.id=(SELECT MAX(id) FROM posts y WHERE y.group_id=g.id "
            "AND y.status NOT IN ('rejected')) WHERE g.category IN ('A','B') AND COALESCE(g.blacklisted,0)=0 "
            "ORDER BY g.category, g.score DESC NULLS LAST")
        for r in rows:
            r["cooldown"] = bool(r["last_published"] and r["last_published"] >= cutoff)
            conf = s["platforms"].get(r["platform"], {})
            r["route"] = ("Ajan + Chrome" if conf.get("via_agent") else
                          "otomatik" if r["platform"] == "telegram" else "elle")
        return rows

    @app.post("/api/groups", dependencies=[Depends(auth)])
    def add_group(g: GroupIn):
        if g.platform not in PLATFORMS:
            raise HTTPException(400, "Bilinmeyen platform")
        ext = g.url.rstrip("/").split("/")[-1].lstrip("@").lower()
        new = pipeline.upsert_candidate(ctx, Candidate(platform=g.platform, external_id=ext, name=g.name, url=g.url,
                                                       members=g.members, description=g.description,
                                                       language=g.language), "panel")
        if not new:
            raise HTTPException(409, "Bu grup zaten kayıtlı")
        gid = one("SELECT id FROM groups WHERE platform=? AND external_id=?", g.platform, ext)["id"]
        with ctx.db.tx() as c:
            c.execute("UPDATE groups SET rules_text=?, topic_id=? WHERE id=?", (g.rules_text, g.topic_id, gid))
        pipeline.analyze_group(ctx, gid)
        return one("SELECT * FROM groups WHERE id=?", gid)

    @app.patch("/api/groups/{gid}", dependencies=[Depends(auth)])
    def patch_group(gid: int, p: GroupPatch):
        g = one("SELECT * FROM groups WHERE id=?", gid)
        if not g:
            raise HTTPException(404)
        sets, args = [], []
        if p.official_status is not None:
            if p.official_status not in ("gayriresmi", "resmi", "kurumsal", "belirsiz"):
                raise HTTPException(400)
            sets.append("official_status=?"); args.append(p.official_status)
        if p.category is not None:
            if p.category not in ("A", "B", "C"):
                raise HTTPException(400)
            sets.append("category=?"); args.append(p.category)
            sets.append("manual_category=?"); args.append(p.category)
            sets.append("status=?"); args.append({"A": "Paylaşıma hazır", "B": "Onay bekliyor",
                                                   "C": "Grup kuralları nedeniyle uygun değil"}[p.category])
            sets.append("reason=?"); args.append("panelden elle belirlendi")
        if p.blacklisted is not None:
            sets.append("blacklisted=?"); args.append(int(p.blacklisted))
            if p.blacklisted:
                sets.append("category='C'"); sets.append("status='Kara listede'")
        for k in ("notes", "topic_id", "rules_text"):
            if getattr(p, k) is not None:
                sets.append(f"{k}=?"); args.append(getattr(p, k))
        if p.is_member is not None:
            sets.append("is_member=?"); args.append(int(p.is_member))
        if sets:
            with ctx.db.tx() as c:
                c.execute(f"UPDATE groups SET {', '.join(sets)} WHERE id=?", (*args, gid))
                if p.blacklisted or p.category == "C":
                    c.execute("UPDATE posts SET status='rejected', updated_at=? WHERE group_id=? AND status IN "
                              "('draft','pending_approval','approved','scheduled','manual_queue')", (now_iso(), gid))
        return one("SELECT * FROM groups WHERE id=?", gid)

    class OverrideIn(BaseModel):
        on: bool

    @app.post("/api/groups/{gid}/rules_override", dependencies=[Depends(auth)])
    def rules_override(gid: int, o: OverrideIn):
        """Set only from the panel by the user, per group: post despite the group's no-promotion rule.
        Approved posts that went to the manual queue only for that rule go back in line (approval unchanged)."""
        one("SELECT id FROM groups WHERE id=?", gid)
        with ctx.db.tx() as c:
            c.execute("UPDATE groups SET rules_override=?, join_status=CASE WHEN ?=1 AND join_status='rules_forbid' "
                      "THEN NULL ELSE join_status END WHERE id=?", (int(o.on), int(o.on), gid))
            moved = 0
            if o.on:
                ids = [r[0] for r in c.execute(
                    "SELECT id FROM posts WHERE group_id=? AND status='manual_queue' AND approved_content_hash=content_hash "
                    "AND error LIKE '%kurallar%'", (gid,))]
                for pid in ids:
                    log_action(c, pid, "rules_override", None, "kurala rağmen paylaşım: kullanıcı kararı")
                    c.execute("UPDATE posts SET status='approved', error=NULL, updated_at=? WHERE id=?", (now_iso(), pid))
                moved = len(ids)
        return {"ok": True, "requeued": moved}

    @app.post("/api/groups/{gid}/analyze", dependencies=[Depends(auth)])
    def reanalyze(gid: int):
        try:
            return pipeline.analyze_group(ctx, gid)
        except Exception as e:
            raise HTTPException(409, str(e))

    @app.post("/api/groups/{gid}/draft", dependencies=[Depends(auth)])
    def draft(gid: int):
        try:
            pid = pipeline.create_post_for_group(ctx, gid)
        except ValueError as e:
            raise HTTPException(409, str(e))
        return get_post(pid)

    # ---------- posts / approval center ----------
    class LinkIn(BaseModel):
        url: str

    class ApproveIn(BaseModel):
        publish_now: bool = True
        scheduled_for: str | None = None

    class TextIn(BaseModel):
        text: str

    class MediaIn(BaseModel):
        media_path: str | None

    class ScheduleIn(BaseModel):
        scheduled_for: str

    class ManualDoneIn(BaseModel):
        post_url: str | None = None

    class NoteIn(BaseModel):
        note: str | None = None

    @app.get("/api/posts", dependencies=[Depends(auth)])
    def posts(status: str | None = None):
        sql = ("SELECT p.*, g.name group_name, g.platform, g.url group_url, g.category, g.official_status, "
               "g.members, g.score, g.reason group_reason FROM posts p JOIN groups g ON g.id=p.group_id")
        if status:
            statuses = status.split(",")
            sql += f" WHERE p.status IN ({','.join('?' * len(statuses))})"
            return many(sql + " ORDER BY p.id DESC LIMIT 300", *statuses)
        return many(sql + " ORDER BY p.id DESC LIMIT 300")

    @app.get("/api/posts/eta", dependencies=[Depends(auth)])
    def posts_eta():
        nxt = None
        if state["scheduler"]:
            j = state["scheduler"].sched.get_job("queue")
            nxt = j.next_run_time.astimezone(timezone.utc) if j and j.next_run_time else None
        return {str(k): v for k, v in pipeline.estimate_times(ctx, nxt).items()}

    @app.post("/api/posts/{pid}/approve", dependencies=[Depends(auth)])
    def approve(pid: int, a: ApproveIn):
        p = get_post(pid)
        if p["status"] not in ("pending_approval", "scheduled", "manual_queue", "blocked", "failed", "draft"):
            raise HTTPException(409, f"Bu durumda onaylanamaz: {p['status']}")
        when = a.scheduled_for if not a.publish_now else now_iso()
        if a.scheduled_for and parse_iso(a.scheduled_for) is None:
            raise HTTPException(400, "Tarih geçersiz")
        with ctx.db.tx() as c:
            log_action(c, pid, "approve", p["content_hash"])
            c.execute("UPDATE posts SET status='approved', approved_content_hash=?, approved_at=?, scheduled_for=?, "
                      "error=NULL, updated_at=? WHERE id=?", (p["content_hash"], now_iso(), when, now_iso(), pid))
        result = {"approved": True}
        g = one("SELECT platform FROM groups WHERE id=?", p["group_id"])
        adapter = ctx.adapters.get(g["platform"])
        if a.publish_now and getattr(adapter, "slow", False) and adapter.supports_auto_post \
                and not ctx.settings.get("dry_run"):
            def bg():
                try:
                    pipeline.publish_post(ctx, pid)
                except Denied:
                    pass  # reason is stored on the post and shown in the live activity
                except Exception:  # noqa: BLE001
                    log.exception("Arka plan paylaşımı başarısız (#%s)", pid)
            threading.Thread(target=bg, daemon=True).start()
            result["publish"] = {"status": "bekliyor", "reason": "Ajan Chrome'da paylaşıyor; sonuç birkaç "
                                 "dakika içinde panelde görünür"}
        elif a.publish_now:
            try:
                result["publish"] = pipeline.publish_post(ctx, pid)
            except Denied as d:
                result["publish"] = ({"status": "manual_queue", "error": d.reason} if d.to_manual
                                     else {"status": "bekliyor", "reason": d.reason})
        return {**result, "post": get_post(pid)}

    def _change_content(pid: int, text: str, media_path: str | None, action: str):
        p = get_post(pid)
        if p["status"] in ("published", "dry_run", "publishing"):
            raise HTTPException(409, "Yayımlanmış gönderi değiştirilemez")
        g = one("SELECT * FROM groups WHERE id=?", p["group_id"])
        chash = content.content_hash(text, media_path)
        # Any change voids an earlier approval (the hash no longer matches).
        status = "pending_approval" if requires_approval(g, ctx.settings.all()) else (
            "manual_queue" if p["status"] == "manual_queue" else "scheduled")
        sched = p["scheduled_for"] or (now_iso() if status == "scheduled" else None)
        with ctx.db.tx() as c:
            log_action(c, pid, action, chash)
            c.execute("UPDATE posts SET text=?, media_path=?, content_hash=?, approved_content_hash=NULL, approved_at=NULL,"
                      " status=?, scheduled_for=?, error=NULL, updated_at=? WHERE id=?",
                      (text, media_path, chash, status, sched, now_iso(), pid))
        problems = content.validate(text, p["language"] or "tr", ctx.settings.get("banned_words"))
        return {"post": get_post(pid), "warnings": problems}

    @app.post("/api/posts/{pid}/edit", dependencies=[Depends(auth)])
    def edit(pid: int, t: TextIn):
        if len(t.text.strip()) < 20:
            raise HTTPException(400, "Metin çok kısa")
        return _change_content(pid, t.text.strip(), get_post(pid)["media_path"], "edit")

    @app.post("/api/posts/{pid}/media", dependencies=[Depends(auth)])
    def change_media(pid: int, m: MediaIn):
        allowed = {x["path"] for x in media.list_media(ctx.settings.all())}
        if m.media_path and m.media_path not in allowed:
            raise HTTPException(400, "Bu dosya medya klasörlerinde değil")
        return _change_content(pid, get_post(pid)["text"], m.media_path, "media")

    @app.post("/api/posts/{pid}/regenerate", dependencies=[Depends(auth)])
    def regenerate(pid: int):
        p = get_post(pid)
        g = one("SELECT * FROM groups WHERE id=?", p["group_id"])
        prev = [r["text"] for r in many("SELECT text FROM posts WHERE status<>'rejected'")]
        n = one("SELECT COUNT(*) n FROM approvals WHERE post_id=? AND action='regenerate'", pid)["n"]
        try:
            out = content.generate(g, ctx.settings.all(), prev, None, seed_offset=1000 + 37 * (n + 1),
                                   brain=ctx.brain)
        except ValueError as e:
            raise HTTPException(409, str(e))
        with ctx.db.tx() as c:
            c.execute("UPDATE posts SET template_key=?, generator=? WHERE id=?", (out["template_key"], out["generator"], pid))
        new_media = p["media_path"]
        if ctx.brain is not None and ctx.brain.uses("media"):  # The agent may also pick a different video/image
            new_media = pipeline.choose_media(ctx, ctx.settings.all(), g, out["language"], seed=pid + n + 1)
        return _change_content(pid, out["text"], new_media, "regenerate")

    @app.post("/api/posts/{pid}/schedule", dependencies=[Depends(auth)])
    def schedule(pid: int, s: ScheduleIn):
        p = get_post(pid)
        if parse_iso(s.scheduled_for) is None:
            raise HTTPException(400, "Tarih geçersiz")
        if p["status"] in ("published", "dry_run", "publishing", "rejected"):
            raise HTTPException(409, "Bu gönderi zamanlanamaz")
        # Scheduling an approval-required post IS the approval of this exact content, given in the panel.
        g = one("SELECT * FROM groups WHERE id=?", p["group_id"])
        with ctx.db.tx() as c:
            if requires_approval(g, ctx.settings.all()):
                log_action(c, pid, "approve", p["content_hash"], f"zamanlandı: {s.scheduled_for}")
                c.execute("UPDATE posts SET status='approved', approved_content_hash=?, approved_at=?, scheduled_for=?, "
                          "updated_at=? WHERE id=?", (p["content_hash"], now_iso(), s.scheduled_for, now_iso(), pid))
            else:
                log_action(c, pid, "schedule", p["content_hash"], s.scheduled_for)
                c.execute("UPDATE posts SET status='scheduled', scheduled_for=?, updated_at=? WHERE id=?",
                          (s.scheduled_for, now_iso(), pid))
        return get_post(pid)

    @app.post("/api/posts/{pid}/reject", dependencies=[Depends(auth)])
    def reject(pid: int, n: NoteIn):
        p = get_post(pid)
        if p["status"] in ("published", "dry_run", "publishing"):
            raise HTTPException(409, "Yayımlanmış gönderi reddedilemez")
        with ctx.db.tx() as c:
            log_action(c, pid, "reject", p["content_hash"], n.note)
            c.execute("UPDATE posts SET status='rejected', updated_at=? WHERE id=?", (now_iso(), pid))
            c.execute("UPDATE groups SET status='Reddedildi' WHERE id=?", (p["group_id"],))
        return get_post(pid)

    @app.post("/api/posts/{pid}/blacklist", dependencies=[Depends(auth)])
    def blacklist(pid: int, n: NoteIn):
        p = get_post(pid)
        reject(pid, n)
        patch_group(p["group_id"], GroupPatch(blacklisted=True, notes=n.note))
        return get_post(pid)

    @app.post("/api/posts/{pid}/manual_done", dependencies=[Depends(auth)])
    def manual_done(pid: int, m: ManualDoneIn):
        """The user posted it by hand (manual platforms): record it so cooldown and reports count it."""
        p = get_post(pid)
        if p["status"] != "manual_queue":
            raise HTTPException(409, "Yalnızca manuel kuyruktaki gönderiler işaretlenebilir")
        with ctx.db.tx() as c:
            log_action(c, pid, "manual_done", p["content_hash"], m.post_url)
            c.execute("UPDATE posts SET status='published', published_at=?, post_url=?, updated_at=? WHERE id=?",
                      (now_iso(), m.post_url, now_iso(), pid))
            c.execute("UPDATE groups SET status='Paylaşıldı' WHERE id=?", (p["group_id"],))
        return get_post(pid)

    @app.post("/api/posts/{pid}/link", dependencies=[Depends(auth)])
    def set_link(pid: int, m: LinkIn):
        p = get_post(pid)
        if p["status"] != "published":
            raise HTTPException(409, "Bağlantı yalnızca paylaşılmış gönderiye eklenir")
        url = m.url.strip()
        if not url.startswith("https://") or len(url) > 500:
            raise HTTPException(400, "Geçerli bir https:// bağlantısı girin")
        with ctx.db.tx() as c:
            c.execute("UPDATE posts SET post_url=?, platform_message_id=CASE WHEN platform_message_id='agent-pending' "
                      "THEN 'agent' ELSE platform_message_id END, updated_at=? WHERE id=?", (url, now_iso(), pid))
        return get_post(pid)

    @app.get("/api/activity", dependencies=[Depends(auth)])
    def activity():
        stale = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(timespec="seconds")
        return {"running": many("SELECT * FROM activity WHERE finished_at IS NULL AND updated_at>=? ORDER BY id", stale),
                "recent": many("SELECT * FROM activity WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 25")}

    @app.post("/api/links/check", dependencies=[Depends(auth)])
    def links_check():
        return pipeline.link_check_run(ctx)

    @app.get("/api/posts/{pid}/history", dependencies=[Depends(auth)])
    def history(pid: int):
        return {"actions": many("SELECT * FROM approvals WHERE post_id=? ORDER BY id", pid),
                "engagement": many("SELECT * FROM engagement WHERE post_id=? ORDER BY id", pid)}

    # ---------- calendar / analytics ----------
    @app.get("/api/calendar", dependencies=[Depends(auth)])
    def calendar(days: int = 14):
        start = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        return many("SELECT p.id, p.status, p.scheduled_for, p.published_at, g.name group_name, g.platform "
                    "FROM posts p JOIN groups g ON g.id=p.group_id WHERE COALESCE(p.published_at, p.scheduled_for)>=? "
                    "OR p.status IN ('scheduled','approved') ORDER BY COALESCE(p.published_at, p.scheduled_for)", start)

    @app.get("/api/analytics", dependencies=[Depends(auth)])
    def analytics():
        with ctx.db.read() as c:
            eng = pipeline.latest_engagement(c)
            rows = [dict(r) for r in c.execute(
                "SELECT p.id, p.template_key, p.language, p.audience, p.published_at, p.post_url, g.name, g.platform, "
                "g.category FROM posts p JOIN groups g ON g.id=p.group_id WHERE p.status='published'")]
            strategy = {r["key"]: r["value"] for r in c.execute("SELECT key, value FROM strategy")}
        for r in rows:
            e = eng.get(r["id"]) or {}
            r.update(views=e.get("views"), reactions=e.get("reactions"), replies=e.get("replies"))
        def agg(key):
            out = {}
            for r in rows:
                k = r.get(key) or "?"
                o = out.setdefault(k, {"posts": 0, "reactions": 0, "replies": 0, "measured": 0})
                o["posts"] += 1
                if r["reactions"] is not None or r["replies"] is not None:
                    o["measured"] += 1
                    o["reactions"] += r["reactions"] or 0
                    o["replies"] += r["replies"] or 0
            return out
        return {"posts": rows, "by_platform": agg("platform"), "by_audience": agg("audience"),
                "by_language": agg("language"), "strategy": strategy,
                "note": "Uygulama indirmeleri bu sistemden ölçülemez (mağaza konsollarında görünür); "
                        "yalnızca platformun verdiği görüntülenme/tepki/yanıt sayıları gösterilir."}

    # ---------- settings / safety ----------
    @app.get("/api/settings", dependencies=[Depends(auth)])
    def get_settings():
        return ctx.settings.all()

    @app.put("/api/settings", dependencies=[Depends(auth)])
    def put_settings(changes: dict):
        try:
            s = ctx.settings.update(changes, actor="panel")
        except SettingsError as e:
            raise HTTPException(400, str(e))
        if state["scheduler"]:
            state["scheduler"].reschedule()
        return s

    @app.post("/api/emergency_stop", dependencies=[Depends(auth)])
    def emergency(on: bool = True):
        s = ctx.settings.update({"emergency_stop": on}, actor="panel")
        from .notify import notify
        notify(ctx.db, "security", "ACİL DURDURMA " + ("AÇILDI: hiçbir paylaşım yapılmaz" if on else "kapatıldı"), None, s)
        return {"emergency_stop": on}

    @app.post("/api/platforms/{platform}/resume", dependencies=[Depends(auth)])
    def resume(platform: str):
        with ctx.db.tx() as c:
            c.execute("DELETE FROM platform_state WHERE platform=?", (platform,))
        return {"resumed": platform}

    @app.get("/api/notifications", dependencies=[Depends(auth)])
    def notifications():
        return many("SELECT * FROM notifications ORDER BY id DESC LIMIT 200")

    @app.post("/api/notifications/read", dependencies=[Depends(auth)])
    def notifications_read():
        with ctx.db.tx() as c:
            c.execute("UPDATE notifications SET read=1 WHERE read=0")
        return {"ok": True}

    @app.post("/api/jobs/{job}/run", dependencies=[Depends(auth)])
    def run_now(job: str):
        if job not in JOBS and job != "report":
            raise HTTPException(404)
        return run_job(ctx, job)

    @app.get("/api/jobs/runs", dependencies=[Depends(auth)])
    def job_runs():
        return many("SELECT * FROM job_runs ORDER BY id DESC LIMIT 100")

    @app.get("/api/media", dependencies=[Depends(auth)])
    def media_list():
        return media.list_media(ctx.settings.all())

    @app.get("/api/media/file", dependencies=[Depends(auth)])
    def media_file(path: str):
        allowed = {x["path"] for x in media.list_media(ctx.settings.all())}
        if path not in allowed:
            raise HTTPException(404)
        return FileResponse(path)

    @app.get("/api/reports", dependencies=[Depends(auth)])
    def reports():
        d = Path(ctx.reports_dir)
        files = sorted(d.glob("*.md"), reverse=True) if d.exists() else []
        return [{"day": f.stem, "text": f.read_text(encoding="utf-8")} for f in files[:30]]

    @app.post("/api/import_csv", dependencies=[Depends(auth)])
    def import_csv():
        path = Path(csv_path)
        if not path.exists():
            raise HTTPException(404, f"{path} bulunamadı (KPO_IMPORT_CSV)")
        res = pipeline.import_csv(ctx, str(path))
        res["analysis"] = pipeline.analysis_run(ctx, limit=200)
        return res

    return app
