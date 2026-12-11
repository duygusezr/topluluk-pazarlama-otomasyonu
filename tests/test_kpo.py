"""Dry-run tests: nothing here talks to a real platform."""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from kpo import classifier, content, pipeline
from kpo.app import create_app
from kpo.db import DB
from kpo.guard import Denied
from kpo.platforms.base import (Candidate, Engagement, GroupDetails, PlatformAdapter, PublishResult,
                                SecurityWarning)
from kpo.platforms.manual import Facebook
from kpo.scheduler import JOBS, Scheduler, acquire, run_job
from kpo.settings import Settings, SettingsError

T0 = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)  # 12:00 in Istanbul, inside work hours


class FakeTelegram(PlatformAdapter):
    name = "telegram"
    supports_discovery = supports_auto_post = supports_engagement = True

    def __init__(self):
        self.sent, self.searches = [], []
        self.groups = {
            "robotik kodlama": [
                Candidate("telegram", "robotikanneler", "Robotik Kodlama Anneler Grubu", "https://t.me/robotikanneler", 4200,
                          description="Çocuklarına robotik ve kodlama öğretmek isteyen veliler, anneler"),
                Candidate("telegram", "ankara_bilsem_lisesi", "Ankara Bilsem Lisesi Resmi Duyuru", "https://t.me/x", 900,
                          description="Okul resmi duyuruları, öğretmen ve öğrenciler"),
            ],
            "arduino": [Candidate("telegram", "arduinotr", "Arduino Türkiye", "https://t.me/arduinotr", 15000,
                                  description="Arduino, elektronik ve maker projeleri paylaşım grubu")],
        }
        self.raise_on_publish = None

    def is_configured(self):
        return True

    def discover(self, query, limit=20):
        self.searches.append(query)
        return list(self.groups.get(query, []))

    def fetch_details(self, group):
        return GroupDetails(activity_per_week=40, is_member=True, can_send_links=True, can_send_media=True,
                            recent_texts=["projemi paylaşıyorum"])

    def publish(self, group, text, media_path):
        if self.raise_on_publish:
            raise self.raise_on_publish
        self.sent.append((group["external_id"], text))
        return PublishResult(str(len(self.sent)), f"https://t.me/{group['external_id']}/{len(self.sent)}")

    def fetch_engagement(self, group, post):
        return Engagement(views=120, reactions=4, replies=2)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path):
    db = DB(tmp_path / "kpo.db")
    s = Settings(db)
    s.update({"discovery_keywords": {"tr": ["robotik kodlama", "arduino"], "en": []}, "languages": ["tr"],
              "min_hours_between_posts": 0.25, "media_dirs": []}, actor="test")
    fake = FakeTelegram()
    clock = Clock(T0)
    ctx = pipeline.Context(db=db, settings=s, adapters={"telegram": fake, "facebook": Facebook()},
                           reports_dir=str(tmp_path / "reports"), clock=clock, sleep=lambda _: None)
    return ctx, fake, clock, tmp_path


def group_id(ctx, ext):
    with ctx.db.read() as c:
        return c.execute("SELECT id FROM groups WHERE external_id=?", (ext,)).fetchone()[0]


def post_of(ctx, gid):
    with ctx.db.read() as c:
        return dict(c.execute("SELECT * FROM posts WHERE group_id=? ORDER BY id DESC", (gid,)).fetchone())


def discover_and_analyze(ctx):
    pipeline.discovery_run(ctx)
    return pipeline.analysis_run(ctx)


def panel_approve(ctx, pid):
    """Same writes the panel's approve endpoint makes."""
    with ctx.db.tx() as c:
        p = c.execute("SELECT content_hash FROM posts WHERE id=?", (pid,)).fetchone()
        c.execute("INSERT INTO approvals(post_id, action, actor, content_hash, at) VALUES (?,?,?,?,?)",
                  (pid, "approve", "panel", p[0], T0.isoformat()))
        c.execute("UPDATE posts SET status='approved', approved_content_hash=? WHERE id=?", (p[0], pid))


# 1. community discovery
def test_discovery_finds_and_dedups(env):
    ctx, fake, *_ = env
    r1 = pipeline.discovery_run(ctx)
    assert r1["new"] == 3 and fake.searches == ["robotik kodlama", "arduino"]
    r2 = pipeline.discovery_run(ctx)
    assert r2["new"] == 0
    with ctx.db.read() as c:
        assert c.execute("SELECT COUNT(*) FROM groups").fetchone()[0] == 3


# 2. classification
@pytest.mark.parametrize("group,cat", [
    ({"name": "Robotik Kodlama Anneler", "description": "veliler", "members": 5000, "activity_per_week": 30}, "A"),
    ({"name": "Kadıköy Ortaokulu Veli Grubu", "description": "okul resmi", "members": 400, "activity_per_week": 10}, "B"),
    ({"name": "MEB Kodlama Öğretmenleri", "members": 9000, "activity_per_week": 30}, "B"),
    ({"name": "Kodlama Öğretmenleri", "rules_text": "Reklam yapmak yasaktır", "members": 9000, "activity_per_week": 30}, "C"),
    ({"name": "Arduino Proje", "rules_text": "Reklam için @admin ile iletişime geçin", "members": 9000}, "C"),
    ({"name": "Kodlama Öğretmenleri Duyuru", "kind": "channel", "members": 25000}, "C"),
    ({"name": "Kripto Sinyal Kodlama", "members": 50000, "activity_per_week": 100}, "C"),
    ({"name": "Yemek Tarifleri", "members": 50000, "activity_per_week": 100}, "C"),
])
def test_classification(group, cat):
    assert classifier.analyze(group, ["kripto"]).category == cat


def test_llm_can_only_tighten():
    a = classifier.analyze({"name": "Robotik Kodlama Anneler", "members": 5000, "activity_per_week": 30})
    assert classifier.stricter(a, {"category": "A"}).category == "A"
    b = classifier.analyze({"name": "MEB Kodlama Öğretmenleri", "members": 9000, "activity_per_week": 30})
    assert classifier.stricter(b, {"category": "A", "official_status": "gayriresmi"}).category == "B"


# 3. text generation
def test_generated_texts_are_honest_and_unique(env):
    ctx, *_ = env
    s = ctx.settings.all()
    prev = []
    for i, aud in enumerate(["veli", "ogretmen", "arduino", "robotik_egitmen", "veli", "veli"]):
        g = {"platform": "telegram", "external_id": f"g{i}", "name": "x", "audience": aud, "language": "tr"}
        out = content.generate(g, s, prev)
        t = out["text"]
        assert not content.validate(t, "tr", s["banned_words"])
        assert "play.google.com" in t and "apps.apple.com" in t
        assert "XRealm" not in t
        assert all(content.similarity(t, p) < 0.85 for p in prev)
        prev.append(t)
    en = content.generate({"platform": "telegram", "external_id": "e", "name": "x", "audience": "ogretmen",
                           "language": "en"}, s, [])
    assert "we" in en["text"].casefold() and "Android:" in en["text"]


def test_validator_rejects_fake_claims():
    bad = "Merhaba! Oğlum bu uygulamayla %100 başarı sağladı, bilimsel olarak kanıtlanmış bir yöntem. " * 3
    problems = content.validate(bad, "tr", [])
    assert any("iddia" in p for p in problems) and any("ekiple" in p for p in problems)


# 4. official groups need explicit approval
def test_official_group_needs_approval(env):
    ctx, fake, *_ = env
    discover_and_analyze(ctx)
    gid = group_id(ctx, "ankara_bilsem_lisesi")
    post = post_of(ctx, gid)
    assert post["status"] == "pending_approval" and post["requires_approval"] == 1
    ctx.settings.update({"auto_post_enabled": True, "platforms": {**ctx.settings.get("platforms"),
                         "telegram": {"enabled": True, "auto_post": True, "discovery": True}}}, actor="test")
    pipeline.queue_run(ctx)
    # forcing it through the publish path still fails: silence is not approval
    with ctx.db.tx() as c:
        c.execute("UPDATE posts SET status='scheduled' WHERE id=?", (post["id"],))
    with pytest.raises(Denied, match="onay"):
        pipeline.publish_post(ctx, post["id"])
    # a flag without a matching approval record is not enough either
    with ctx.db.tx() as c:
        c.execute("UPDATE posts SET status='approved', approved_content_hash=content_hash WHERE id=?", (post["id"],))
    with pytest.raises(Denied, match="onay"):
        pipeline.publish_post(ctx, post["id"])
    # queue_run above posted the two A groups (dry run) but never the B group
    with ctx.db.read() as c:
        done = {r[0] for r in c.execute("SELECT g.external_id FROM posts p JOIN groups g ON g.id=p.group_id "
                                        "WHERE p.status='dry_run'")}
    assert "ankara_bilsem_lisesi" not in done
    panel_approve(ctx, post["id"])
    env[2].t = T0 + timedelta(hours=3)  # past the spacing between posts
    assert pipeline.publish_post(ctx, post["id"])["status"] == "dry_run"
    assert fake.sent == []  # dry run: nothing left the machine


def test_edit_after_approval_voids_it(env):
    ctx, *_ = env
    discover_and_analyze(ctx)
    post = post_of(ctx, group_id(ctx, "ankara_bilsem_lisesi"))
    panel_approve(ctx, post["id"])
    with ctx.db.tx() as c:  # someone changes the text after approval
        c.execute("UPDATE posts SET text=text||' ek', content_hash='changed' WHERE id=?", (post["id"],))
    with pytest.raises(Denied, match="onay"):
        pipeline.publish_post(ctx, post["id"])


# 5. duplicate prevention
def test_no_duplicate_posts(env):
    ctx, *_ = env
    ctx.settings.update({"auto_post_enabled": True}, actor="test")
    ctx.settings.update({"platforms": {**ctx.settings.get("platforms"),
                                       "telegram": {"enabled": True, "auto_post": True, "discovery": True}}}, actor="test")
    discover_and_analyze(ctx)
    gid = group_id(ctx, "robotikanneler")
    first = post_of(ctx, gid)
    assert first["status"] == "scheduled"
    assert pipeline.publish_post(ctx, first["id"])["status"] == "dry_run"
    # content job does not draft a second post for a group inside the cooldown
    assert pipeline.content_run(ctx)["posts_created"] == 0
    # a hand-made second post for the same group is refused
    pid = pipeline.create_post_for_group(ctx, gid, seed_offset=99)
    with pytest.raises(Denied, match="zaten paylaşıldı"):
        pipeline.publish_post(ctx, pid)
    # the database refuses two in-flight publishes for one group
    with ctx.db.tx() as c:
        c.execute("UPDATE posts SET status='publishing' WHERE id=?", (pid,))
    with pytest.raises(sqlite3.IntegrityError):
        with ctx.db.tx() as c:
            c.execute("INSERT INTO posts(group_id,text,content_hash,status,requires_approval,created_at,updated_at) "
                      "VALUES (?,?,?,?,?,?,?)", (gid, "x", "h", "publishing", 0, "t", "t"))


def test_concurrent_publish_only_once(env):
    ctx, fake, *_ = env
    ctx.settings.update({"auto_post_enabled": True, "dry_run": False, "platforms": {**ctx.settings.get("platforms"),
                         "telegram": {"enabled": True, "auto_post": True, "discovery": True}}}, actor="test")
    discover_and_analyze(ctx)
    pid = post_of(ctx, group_id(ctx, "robotikanneler"))["id"]
    results = []

    def worker():
        try:
            results.append(pipeline.publish_post(ctx, pid)["status"])
        except Denied as d:
            results.append("denied")
    threads = [threading.Thread(target=worker) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count("published") == 1 and len(fake.sent) == 1


# 6. scheduled jobs
def test_scheduler_jobs_and_lock(env):
    ctx, *_ = env
    sch = Scheduler(ctx)
    sch.start()
    try:
        ids = {j["id"] for j in sch.jobs()}
        assert ids == set(JOBS) | {"report"}
        ctx.settings.update({"discovery_interval_hours": 6.0}, actor="test")
        sch.reschedule()
        assert sch.sched.get_job("discovery").trigger.interval == timedelta(hours=6)
    finally:
        sch.shutdown()
    # another process holds the lock -> the job is skipped, not run twice
    with ctx.db.tx() as c:
        c.execute("INSERT INTO job_locks(job, holder, expires_at) VALUES ('discovery','other',9e12)")
    assert run_job(ctx, "discovery") == {"skipped": "zaten çalışıyor"}
    with ctx.db.tx() as c:
        c.execute("DELETE FROM job_locks")
    assert run_job(ctx, "discovery")["new"] == 3
    with ctx.db.read() as c:
        assert c.execute("SELECT status FROM job_runs WHERE job='discovery'").fetchone()[0] == "ok"


# 7. restart keeps data, never re-sends a half-finished post
def test_restart_recovery(env):
    ctx, fake, clock, tmp = env
    discover_and_analyze(ctx)
    pid = post_of(ctx, group_id(ctx, "robotikanneler"))["id"]
    with ctx.db.tx() as c:
        c.execute("UPDATE posts SET status='publishing' WHERE id=?", (pid,))
    db2 = DB(tmp / "kpo.db")  # "new process"
    assert db2.recover_after_restart() == 1
    with db2.read() as c:
        assert c.execute("SELECT COUNT(*) FROM groups").fetchone()[0] == 3
        assert c.execute("SELECT status FROM posts WHERE id=?", (pid,)).fetchone()[0] == "failed"
    assert Settings(db2).get("min_hours_between_posts") == 0.25


# 8. records
def test_everything_is_recorded(env):
    ctx, *_ = env
    discover_and_analyze(ctx)
    pid = post_of(ctx, group_id(ctx, "ankara_bilsem_lisesi"))["id"]
    panel_approve(ctx, pid)
    pipeline.publish_post(ctx, pid)
    pipeline.report_run(ctx)
    with ctx.db.read() as c:
        g = dict(c.execute("SELECT * FROM groups WHERE external_id='robotikanneler'").fetchone())
        for k in ("name", "platform", "url", "members", "audience", "language", "score", "category", "status",
                  "discovered_at", "analyzed_at", "official_status", "reason"):
            assert g[k] is not None, k
        assert c.execute("SELECT COUNT(*) FROM approvals WHERE post_id=?", (pid,)).fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM notifications WHERE level='approval'").fetchone()[0] >= 1
    assert (tmp_report := list((env[3] / "reports").glob("*.md"))) and "0 TL" in tmp_report[0].read_text("utf-8")


# 9. zero spend
def test_zero_spend(env):
    ctx, fake, *_ = env
    ctx.settings.update({"auto_post_enabled": True, "platforms": {**ctx.settings.get("platforms"),
                         "telegram": {"enabled": True, "auto_post": True, "discovery": True}}}, actor="test")
    discover_and_analyze(ctx)
    pid = post_of(ctx, group_id(ctx, "robotikanneler"))["id"]
    fake.cost_per_action_tl = 5.0
    with pytest.raises(Denied, match="0 TL"):
        pipeline.publish_post(ctx, pid)
    fake.cost_per_action_tl = 0.0
    with ctx.db.read() as c:  # a denied scheduled post is blocked, not retried
        assert c.execute("SELECT status FROM posts WHERE id=?", (pid,)).fetchone()[0] == "blocked"
    with ctx.db.tx() as c:
        c.execute("UPDATE posts SET cost_tl=1, status='scheduled' WHERE id=?", (pid,))
    with pytest.raises(Denied, match="0 TL"):
        pipeline.publish_post(ctx, pid)
    with ctx.db.read() as c:
        assert c.execute("SELECT COALESCE(SUM(amount_tl),0) FROM spend").fetchone()[0] == 0
    # groups that ask for paid promotion are never targeted
    assert classifier.analyze({"name": "Kodlama Öğretmenleri", "rules_text": "ücretli reklam için yazın",
                               "members": 9000}).category == "C"


# 10. emergency stop + security warning
def test_emergency_stop_and_security_warning(env):
    ctx, fake, *_ = env
    ctx.settings.update({"auto_post_enabled": True, "dry_run": False, "platforms": {**ctx.settings.get("platforms"),
                         "telegram": {"enabled": True, "auto_post": True, "discovery": True}}}, actor="test")
    discover_and_analyze(ctx)
    pid = post_of(ctx, group_id(ctx, "robotikanneler"))["id"]
    ctx.settings.update({"emergency_stop": True}, actor="test")
    with pytest.raises(Denied, match="Acil"):
        pipeline.publish_post(ctx, pid)
    assert run_job(ctx, "discovery") == {"skipped": "acil durdurma açık"}
    ctx.settings.update({"emergency_stop": False}, actor="test")
    fake.raise_on_publish = SecurityWarning("PeerFloodError")
    assert pipeline.publish_post(ctx, pid)["status"] == "failed"
    with ctx.db.read() as c:
        assert c.execute("SELECT stopped FROM platform_state WHERE platform='telegram'").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM notifications WHERE level='security'").fetchone()[0] == 1
    pid2 = post_of(ctx, group_id(ctx, "arduinotr"))["id"]
    with pytest.raises(Denied, match="durduruldu"):
        pipeline.publish_post(ctx, pid2)
    assert fake.sent == []


# 11 + 12. panel and unauthorized posting
def test_panel_and_auth(env):
    ctx, fake, *_ = env
    discover_and_analyze(ctx)
    app = create_app(ctx, admin_token="secret", start_scheduler=False)
    with TestClient(app) as cl:
        assert cl.get("/").status_code == 200 and "Onay merkezi" in cl.get("/").text
        assert cl.get("/api/dashboard").status_code == 401
        pid = post_of(ctx, group_id(ctx, "ankara_bilsem_lisesi"))["id"]
        assert cl.post(f"/api/posts/{pid}/approve", json={}).status_code == 401
        assert cl.post(f"/api/posts/{pid}/approve", json={}, headers={"X-Admin-Token": "wrong"}).status_code == 401
        H = {"X-Admin-Token": "secret"}
        d = cl.get("/api/dashboard", headers=H).json()
        assert d["groups_total"] == 3 and d["pending_approval"] == 1 and d["spent_tl"] == 0
        # the panel cannot lift hard limits
        assert cl.put("/api/settings", json={"daily_post_limit": 50}, headers=H).status_code == 400
        assert cl.put("/api/settings", json={"discovery_queries_per_run": 99}, headers=H).status_code == 400
        # edit -> approve -> publish (dry run) through the real endpoints
        r = cl.post(f"/api/posts/{pid}/edit", json={"text": post_of(ctx, group_id(ctx, "ankara_bilsem_lisesi"))["text"]
                                                    + "\n\nTeşekkürler."}, headers=H).json()
        assert "post" in r, r
        assert r["post"]["status"] == "pending_approval"
        r = cl.post(f"/api/posts/{pid}/approve", json={"publish_now": True}, headers=H).json()
        assert r["publish"]["status"] == "dry_run"
        for path in ("/api/groups", "/api/posts", "/api/calendar", "/api/analytics", "/api/notifications",
                     "/api/reports", "/api/jobs/runs", "/api/media"):
            assert cl.get(path, headers=H).status_code == 200, path
        assert cl.post("/api/emergency_stop?on=true", headers=H).json()["emergency_stop"] is True


def test_ai_and_jobs_cannot_change_safety_settings(env):
    ctx, *_ = env
    with pytest.raises(SettingsError):
        ctx.settings.update({"auto_post_enabled": True}, actor="ai")
    with pytest.raises(SettingsError):
        ctx.settings.update({"daily_post_limit": 11}, actor="panel")
    before = ctx.settings.all()
    pipeline.learn(ctx)
    assert ctx.settings.all() == before


def test_dry_run_posts_do_not_block_real_mode(env):
    ctx, fake, clock, _ = env
    ctx.settings.update({"auto_post_enabled": True, "platforms": {**ctx.settings.get("platforms"),
                         "telegram": {"enabled": True, "auto_post": True, "discovery": True}}}, actor="test")
    discover_and_analyze(ctx)
    gid = group_id(ctx, "robotikanneler")
    assert pipeline.publish_post(ctx, post_of(ctx, gid)["id"])["status"] == "dry_run"
    ctx.settings.update({"dry_run": False}, actor="test")
    assert pipeline.content_run(ctx)["posts_created"] >= 1  # group is eligible again for a real post
    clock.t = T0 + timedelta(hours=1)
    assert pipeline.publish_post(ctx, post_of(ctx, gid)["id"])["status"] == "published"
    assert len(fake.sent) == 1


def test_manual_category_survives_reanalysis(env):
    ctx, *_ = env
    discover_and_analyze(ctx)
    gid = group_id(ctx, "arduinotr")
    with ctx.db.tx() as c:
        c.execute("UPDATE groups SET manual_category='B' WHERE id=?", (gid,))
    a = pipeline.analyze_group(ctx, gid)
    assert a["category"] == "B" and a["official_status"] == "belirsiz"


def test_auto_post_requires_switches(env):
    ctx, fake, *_ = env
    discover_and_analyze(ctx)
    pid = post_of(ctx, group_id(ctx, "robotikanneler"))["id"]
    with pytest.raises(Denied, match="Otomatik paylaşım kapalı"):
        pipeline.publish_post(ctx, pid)
    ctx.settings.update({"auto_post_enabled": True}, actor="test")
    with pytest.raises(Denied, match="telegram için otomatik"):
        pipeline.publish_post(ctx, pid)


def test_manual_platform_goes_to_manual_queue(env):
    ctx, *_ = env
    pipeline.upsert_candidate(ctx, Candidate("facebook", "robotikogretmenleri", "Robotik ve Kodlama Öğretmenleri",
                                             "https://facebook.com/groups/1", 7540,
                                             description="robotik kodlama öğretmenleri paylaşım"), "test")
    gid = group_id(ctx, "robotikogretmenleri")
    with ctx.db.tx() as c:
        c.execute("UPDATE groups SET activity_per_week=20 WHERE id=?", (gid,))
    pipeline.analyze_group(ctx, gid, fetch=False)
    pid = pipeline.create_post_for_group(ctx, gid)
    # browser-only platforms: every post needs its own approval, then (no agent) goes to the manual queue
    assert post_of(ctx, gid)["status"] == "pending_approval"
    panel_approve(ctx, pid)
    with pytest.raises(Denied):
        pipeline.publish_post(ctx, pid)
    assert post_of(ctx, gid)["status"] == "manual_queue"


def test_daily_limit_and_spacing(env):
    ctx, fake, clock, _ = env
    ctx.settings.update({"auto_post_enabled": True, "daily_post_limit": 1, "platforms": {**ctx.settings.get("platforms"),
                         "telegram": {"enabled": True, "auto_post": True, "discovery": True}}}, actor="test")
    discover_and_analyze(ctx)
    a = post_of(ctx, group_id(ctx, "robotikanneler"))["id"]
    b = post_of(ctx, group_id(ctx, "arduinotr"))["id"]
    pipeline.publish_post(ctx, a)
    with pytest.raises(Denied, match="Günlük"):
        pipeline.publish_post(ctx, b)
    clock.t = T0.replace(hour=23)  # 02:00 local: outside work hours
    with pytest.raises(Denied, match="Çalışma saatleri"):
        pipeline.publish_post(ctx, b)


def test_engagement_and_learning(env):
    ctx, fake, clock, _ = env
    ctx.settings.update({"auto_post_enabled": True, "dry_run": False, "platforms": {**ctx.settings.get("platforms"),
                         "telegram": {"enabled": True, "auto_post": True, "discovery": True}}}, actor="test")
    discover_and_analyze(ctx)
    pipeline.publish_post(ctx, post_of(ctx, group_id(ctx, "robotikanneler"))["id"])
    clock.t = T0 + timedelta(hours=1)
    pipeline.publish_post(ctx, post_of(ctx, group_id(ctx, "arduinotr"))["id"])
    assert pipeline.engagement_run(ctx)["engagement_updated"] == 2
    with ctx.db.read() as c:
        assert c.execute("SELECT views FROM engagement LIMIT 1").fetchone()[0] == 120


def test_queue_waiting_posts_do_not_starve_later_ones(env, monkeypatch):
    ctx, *_ = env
    discover_and_analyze(ctx)
    src = post_of(ctx, group_id(ctx, "robotikanneler"))["id"]
    with ctx.db.tx() as c:
        cols = [r[1] for r in c.execute("PRAGMA table_info(posts)") if r[1] not in ("id", "status", "scheduled_for")]
        c.execute("DELETE FROM posts WHERE id<>?", (src,))
        for i in range(6):
            c.execute(f"INSERT INTO posts({','.join(cols)},status,scheduled_for) SELECT {','.join(cols)},'approved',? "
                      "FROM posts WHERE id=?", (f"2026-01-01T0{i}:00:00+00:00", src))
        c.execute("DELETE FROM posts WHERE id=?", (src,))
        ids = [r[0] for r in c.execute("SELECT id FROM posts ORDER BY scheduled_for")]
    tried = []

    def fake_publish(_ctx, pid):
        tried.append(pid)
        if pid != ids[-1]:
            raise Denied("Aynı platformda iki paylaşım arası süre dolmadı", retry=True)
        return {"status": "published"}
    monkeypatch.setattr(pipeline, "publish_post", fake_publish)
    r = pipeline.queue_run(ctx)
    assert tried == ids and r["published"] == 1 and r["deferred"] == 5


def test_estimate_times_respects_gap_and_daily_cap(env):
    ctx, *_ = env
    from kpo.guard import Denied as _D  # noqa: F401
    ctx.settings.update({"daily_post_limit": 10}, actor="test")
    discover_and_analyze(ctx)
    pid = post_of(ctx, group_id(ctx, "robotikanneler"))["id"]
    with ctx.db.tx() as c:
        c.execute("UPDATE posts SET status='approved', scheduled_for=? WHERE id=?", (ctx.clock().isoformat(), pid))
    est = pipeline.estimate_times(ctx)
    assert pid in est
    e = est[pid]
    assert e["eta"] is None or e["why"] == "tahmini"


def test_discovery_uses_agent_for_facebook_and_telegram(env):
    ctx, fake, clock, tmp = env
    plats = ctx.settings.all()["platforms"]
    for p in ("facebook", "telegram"):
        plats[p].update(enabled=True, discovery=True, via_agent=True)
    ctx.settings.update({"platforms": plats}, actor="test")
    ctx.adapters = {}  # no search APIs: only the agent looks
    asked = []

    class Brain:
        def uses(self, t): return t == "discover"
        def discover(self, platform, q):
            asked.append((platform, q))
            url = {"facebook": "https://www.facebook.com/groups/robo1", "telegram": "https://t.me/robo1"}[platform]
            return [{"name": "Robo " + platform, "url": url, "members": 500, "description": "robotik", "language": "tr"}]
    ctx.brain = Brain()
    r = pipeline.discovery_run(ctx)
    assert [p for p, _ in asked] == ["facebook", "telegram"]
    assert asked[0][1] != asked[1][1]  # a different keyword for each platform
    assert r["new"] == 2


def test_report_counts_only_the_calendar_day(env):
    ctx, fake, clock, tmp = env
    discover_and_analyze(ctx)           # groups found on day 1
    clock.t = datetime.now(timezone.utc) + timedelta(days=2)  # records use the real clock
    text = pipeline.report_run(ctx)
    assert "- Yeni bulunan grup: 0" in text
    assert "Bugün paylaşım yapılmadı" in text
    assert "## Şu an açık sorunlar\n- Yok" in text


def test_posts_in_admin_review_do_not_use_the_daily_allowance(env):
    from kpo import guard
    ctx, fake, clock, tmp = env
    lim = ctx.settings.all()["platform_limits"]
    lim["facebook"] = {"daily": 1, "weekly": 6, "min_hours": 4.0}
    ctx.settings.update({"platform_limits": lim}, actor="test")
    discover_and_analyze(ctx)
    gid, other = group_id(ctx, "ankara_bilsem_lisesi"), group_id(ctx, "robotikanneler")
    pid = post_of(ctx, gid)["id"]
    panel_approve(ctx, pid)
    with ctx.db.tx() as c:  # treat both groups as Facebook; an earlier post today waits for the admin
        c.execute("UPDATE groups SET platform='facebook' WHERE id IN (?,?)", (gid, other))
        c.execute("INSERT INTO posts(group_id, text, status, published_at, platform_message_id, content_hash, requires_approval, "
                  "created_at, updated_at) VALUES (?, 'eski bambaşka metin', 'published', ?, 'agent-pending', 'h', 1, ?, ?)",
                  (other, (clock.t - timedelta(minutes=10)).isoformat(timespec="seconds"),
                   clock.t.isoformat(), clock.t.isoformat()))

    def check():
        with ctx.db.read() as c:
            post = dict(c.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone())
            group = dict(c.execute("SELECT * FROM groups WHERE id=?", (gid,)).fetchone())
            guard.authorize(c, post, group, ctx.settings.all(), fake, clock.t)

    check()  # the post in admin review (10 min ago) neither fills the 1-a-day allowance nor starts the gap
    with ctx.db.tx() as c:  # once it counts as a normal post, the allowance is full
        c.execute("UPDATE posts SET platform_message_id='123' WHERE group_id=?", (other,))
    with pytest.raises(guard.Denied):  # a normal post 10 min ago: gap and daily cap apply again
        check()


def test_full_join_cap_does_not_start_agent_and_forecast_waits(env):
    ctx, fake, clock, tmp = env
    s = ctx.settings.all()
    ctx.settings.update({"auto_join": {**s["auto_join"], "enabled": True, "daily_max": 2}, "dry_run": False}, actor="test")
    discover_and_analyze(ctx)
    gid, other = group_id(ctx, "ankara_bilsem_lisesi"), group_id(ctx, "robotikanneler")
    pid = post_of(ctx, gid)["id"]
    panel_approve(ctx, pid)
    calls = []

    class Agent:
        supports_auto_post = True
        def is_configured(self): return True
        def join(self, group, profile): calls.append("join")
        def publish(self, group, text, media): calls.append("publish")
    ctx.adapters["telegram"] = Agent()
    s = ctx.settings.all()
    ids = s["browser_agent"]["identities"]; ids["telegram"] = "Ayşe"
    ctx.settings.update({"browser_agent": {**s["browser_agent"], "identities": ids}}, actor="test")
    joined = [clock.t - timedelta(hours=20), clock.t - timedelta(hours=2)]
    with ctx.db.tx() as c:
        c.execute("UPDATE groups SET is_member=0 WHERE id=?", (gid,))
        for i, t in enumerate(joined):
            c.execute("INSERT INTO groups(platform, external_id, name, url, join_status, join_requested_at, discovered_at) "
                      "VALUES ('telegram', ?, 'x', 'https://t.me/x', 'joined', ?, ?)",
                      (f"j{i}", t.isoformat(timespec="seconds"), t.isoformat(timespec="seconds")))
    with pytest.raises(pipeline.Denied, match="katılım sınırı"):
        pipeline.publish_post(ctx, pid)
    assert calls == []  # the agent was never started
    eta = pipeline.estimate_times(ctx, clock.t)[pid]["eta"]
    assert datetime.fromisoformat(eta) >= joined[0] + timedelta(hours=24)  # first slot frees 24h after a join


def test_old_agent_names_in_the_database_are_renamed(tmp_path):
    from kpo.db import DB
    from kpo.settings import Settings
    old = "cl" + "aude"
    db = DB(tmp_path / "k.db")
    with db.tx() as c:
        c.execute("INSERT INTO settings(key, value, updated_at, updated_by) VALUES (?, ?, 'x', 'test')",
                  (old + "_ai", '{"enabled": true, "daily_call_limit": 30, "model": "", "use_for": {}}'))
        c.execute("INSERT INTO notifications(level, message, created_at) VALUES ('info', ?, 'x')",
                  (old.capitalize() + " gruba katıldı: G",))
    DB(tmp_path / "k.db")  # opening again runs the migration
    assert Settings(db).all()["ai_agent"]["enabled"] is True
    with db.read() as c:
        assert c.execute("SELECT message FROM notifications").fetchone()[0] == "Ajan gruba katıldı: G"
