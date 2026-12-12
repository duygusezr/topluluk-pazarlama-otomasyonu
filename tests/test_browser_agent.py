"""Browser agent adapter, with a fake runner instead of the real CLI (nothing is posted)."""
from kpo.agent_cli import PAID_KEY_ENV

from kpo.agent_cli import CHROME_TOOLS
import json
import subprocess
import sys
from datetime import timedelta

import pytest

from kpo import pipeline
from kpo.platforms.base import Candidate
from kpo.platforms.browser_agent import ChromeFacebook, ChromeReddit, reddit_title
from kpo.guard import Denied

from test_kpo import T0, env, group_id, panel_approve, post_of  # noqa: F401  (fixture reuse)


class Runner:
    def __init__(self, result=None, stdout=None, raise_exc=None):
        self.calls, self.result, self.stdout, self.raise_exc = [], result, stdout, raise_exc

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        if self.raise_exc:
            raise self.raise_exc
        out = self.stdout if self.stdout is not None else json.dumps(
            {"type": "result", "is_error": False, "result": "Tamam.\nKPO_RESULT " + json.dumps(self.result)})
        return subprocess.CompletedProcess(cmd, 0, out, "")


def setup(ctx, tmp, runner, cls=ChromeFacebook, platform="facebook", dry=False):
    plats = ctx.settings.get("platforms")
    plats[platform] = {**plats[platform], "enabled": True, "via_agent": True}
    ctx.settings.update({"platforms": plats, "dry_run": dry,
                         "browser_agent": {**ctx.settings.get("browser_agent"), "cli_path": sys.executable,
                                           "identities": {platform: "Kıvılcım Ekibi"}}}, actor="test")
    ctx.adapters[platform] = cls(ctx.settings.all, tmp / "agent", runner=runner)
    pipeline.upsert_candidate(ctx, Candidate(platform, "robotikogretmenleri", "Robotik ve Kodlama Öğretmenleri",
                                             f"https://{platform}.com/groups/1", 7540,
                                             description="robotik kodlama öğretmenleri paylaşım"), "test")
    gid = group_id(ctx, "robotikogretmenleri")
    with ctx.db.tx() as c:
        c.execute("UPDATE groups SET activity_per_week=20 WHERE id=?", (gid,))
    pipeline.analyze_group(ctx, gid, fetch=False)
    return pipeline.create_post_for_group(ctx, gid), gid


def test_agent_needs_approval_and_posts_exact_text(env, monkeypatch):
    monkeypatch.delenv(PAID_KEY_ENV, raising=False)
    ctx, _, _, tmp = env
    r = Runner({"status": "published", "url": "https://facebook.com/groups/1/posts/9", "note": ""})
    pid, gid = setup(ctx, tmp, r)
    assert post_of(ctx, gid)["status"] == "pending_approval"
    ctx.settings.update({"auto_post_enabled": True}, actor="test")
    pipeline.queue_run(ctx)
    with ctx.db.tx() as c:  # even forced into the queue, no approval -> no run
        c.execute("UPDATE posts SET status='scheduled' WHERE id=?", (pid,))
    with pytest.raises(Denied, match="onay"):
        pipeline.publish_post(ctx, pid)
    assert r.calls == []
    panel_approve(ctx, pid)
    res = pipeline.publish_post(ctx, pid)
    assert res["status"] == "published" and res["url"].endswith("/posts/9")
    cmd, kw = r.calls[0]
    prompt = cmd[cmd.index("-p") + 1]
    assert post_of(ctx, gid)["text"] in prompt and "Kıvılcım Ekibi" in prompt
    assert "--chrome" in cmd and "Bash" in cmd[cmd.index("--disallowedTools"):]
    assert PAID_KEY_ENV not in kw["env"]


def test_agent_not_called_in_dry_run(env, monkeypatch):
    monkeypatch.delenv(PAID_KEY_ENV, raising=False)
    ctx, _, _, tmp = env
    r = Runner({"status": "published", "url": "", "note": ""})
    pid, _ = setup(ctx, tmp, r, dry=True)
    panel_approve(ctx, pid)
    assert pipeline.publish_post(ctx, pid)["status"] == "dry_run" and r.calls == []


@pytest.mark.parametrize("status,final,stopped", [
    ("security_warning", "failed", True), ("not_member", "manual_queue", False),
    ("identity_mismatch", "manual_queue", False), ("rules_forbid", "manual_queue", False),
    ("failed", "failed", False),
])
def test_agent_outcomes(env, monkeypatch, status, final, stopped):
    monkeypatch.delenv(PAID_KEY_ENV, raising=False)
    ctx, _, _, tmp = env
    pid, gid = setup(ctx, tmp, Runner({"status": status, "url": "", "note": "x"}))
    panel_approve(ctx, pid)
    assert pipeline.publish_post(ctx, pid)["status"] == final
    with ctx.db.read() as c:
        row = c.execute("SELECT stopped FROM platform_state WHERE platform='facebook'").fetchone()
    assert bool(row and row[0]) == stopped


def test_agent_usage_limit_pauses_not_paid(env, monkeypatch):
    monkeypatch.delenv(PAID_KEY_ENV, raising=False)
    ctx, _, _, tmp = env
    out = json.dumps({"type": "result", "is_error": True, "result": "AI usage limit reached"})
    pid, _ = setup(ctx, tmp, Runner(stdout=out))
    panel_approve(ctx, pid)
    assert pipeline.publish_post(ctx, pid)["status"] == "approved"  # kept, retried after the pause
    with ctx.db.read() as c:
        assert c.execute("SELECT paused_until FROM platform_state WHERE platform='facebook'").fetchone()[0]


def test_agent_timeout_is_not_retried(env, monkeypatch):
    monkeypatch.delenv(PAID_KEY_ENV, raising=False)
    ctx, _, _, tmp = env
    pid, _ = setup(ctx, tmp, Runner(raise_exc=subprocess.TimeoutExpired("agent", 600)))
    panel_approve(ctx, pid)
    assert pipeline.publish_post(ctx, pid)["status"] == "failed"


def test_agent_refuses_paid_api_key(env, monkeypatch):
    ctx, _, _, tmp = env
    r = Runner({"status": "published", "url": "", "note": ""})
    pid, gid = setup(ctx, tmp, r)
    monkeypatch.setenv(PAID_KEY_ENV, "sk-test")
    panel_approve(ctx, pid)
    with pytest.raises(Denied):
        pipeline.publish_post(ctx, pid)
    assert r.calls == [] and post_of(ctx, gid)["status"] == "manual_queue"


def test_reddit_gets_title_and_no_media(env, monkeypatch):
    monkeypatch.delenv(PAID_KEY_ENV, raising=False)
    ctx, _, _, tmp = env
    r = Runner({"status": "pending_review", "url": "", "note": "mod onayı"})
    pid, _ = setup(ctx, tmp, r, cls=ChromeReddit, platform="reddit")
    panel_approve(ctx, pid)
    assert pipeline.publish_post(ctx, pid)["status"] == "published"
    prompt = r.calls[0][0][r.calls[0][0].index("-p") + 1]
    assert "Post title (Reddit):" in prompt and "rules_forbid" in prompt
    assert len(reddit_title("x" * 300)) <= 120


def post_of_id(ctx, pid):
    with ctx.db.read() as c:
        return c.execute("SELECT status FROM posts WHERE id=?", (pid,)).fetchone()[0]


def make_posts(ctx, tmp, r, n):
    """n approved Facebook posts to n different groups."""
    pid0, _ = setup(ctx, tmp, r)
    pids = [pid0]
    for i in range(1, n):
        pipeline.upsert_candidate(ctx, Candidate("facebook", f"g{i}", f"Robotik Kodlama Grubu {i}",
                                                 f"https://facebook.com/groups/x{i}", 5000,
                                                 description="robotik kodlama öğretmenleri paylaşım"), "test")
        gid = group_id(ctx, f"g{i}")
        with ctx.db.tx() as c:
            c.execute("UPDATE groups SET activity_per_week=20 WHERE id=?", (gid,))
        pipeline.analyze_group(ctx, gid, fetch=False)
        pids.append(pipeline.create_post_for_group(ctx, gid))
    for p in pids:
        panel_approve(ctx, p)
    with ctx.db.tx() as c:  # different texts so the similarity rule does not interfere
        for i, p in enumerate(pids):
            c.execute("UPDATE posts SET text=? WHERE id=?", (f"Farklı metin {i} " + "kelime " * 40 * (i + 1), p))
    return pids


def test_browser_platform_gap_daily_and_weekly_limits(env, monkeypatch):
    monkeypatch.delenv(PAID_KEY_ENV, raising=False)
    ctx, _, clock, tmp = env
    r = Runner({"status": "published", "url": "", "note": ""})
    ctx.settings.update({"min_hours_between_posts": 0.25, "daily_post_limit": 10,
                         "platform_limits": {**ctx.settings.get("platform_limits"),
                                             "facebook": {"daily": 2, "weekly": 3, "min_hours": 3.0}}}, actor="test")
    a, b, c3, d = make_posts(ctx, tmp, r, 4)
    assert pipeline.publish_post(ctx, a)["status"] == "published"
    clock.t += timedelta(hours=1)
    with pytest.raises(Denied, match="3 saat"):
        pipeline.publish_post(ctx, b)
    assert post_of_id(ctx, b) == "approved"  # waits, kept for later
    clock.t += timedelta(hours=2, minutes=5)
    assert pipeline.publish_post(ctx, b)["status"] == "published"
    clock.t += timedelta(hours=3, minutes=5)
    with pytest.raises(Denied, match="günlük"):
        pipeline.publish_post(ctx, c3)
    clock.t += timedelta(days=1)
    assert pipeline.publish_post(ctx, c3)["status"] == "published"
    clock.t += timedelta(days=1)
    with pytest.raises(Denied, match="haftalık"):
        pipeline.publish_post(ctx, d)
    assert post_of_id(ctx, d) == "approved"
    assert len(r.calls) == 3


def test_browser_limits_cannot_exceed_hard_caps(env):
    ctx, *_ = env
    base = ctx.settings.get("platform_limits")
    for bad in ({"daily": 5, "weekly": 6, "min_hours": 4.0}, {"daily": 1, "weekly": 50, "min_hours": 4.0},
                {"daily": 1, "weekly": 3, "min_hours": 0.5}):
        with pytest.raises(ValueError):
            ctx.settings.update({"platform_limits": {**base, "facebook": bad}}, actor="panel")


class JoinRunner(Runner):
    """First publish says not_member, join answers join_status, then publish succeeds."""

    def __init__(self, join_status):
        super().__init__()
        self.join_status, self.published = join_status, False

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        prompt = cmd[cmd.index("-p") + 1]
        if prompt.startswith("Join ONE"):
            res = {"status": self.join_status, "note": "test"}
        elif self.join_status in ("joined", "already_member") and len(self.calls) > 2:
            res = {"status": "published", "url": "https://facebook.com/groups/1/posts/5", "note": ""}
        else:
            res = {"status": "not_member", "url": "", "note": "Gruba katıl düğmesi var"}
        out = json.dumps({"type": "result", "result": "KPO_RESULT " + json.dumps(res)})
        return subprocess.CompletedProcess(cmd, 0, out, "")


def join_on(ctx, n=3):
    ctx.settings.update({"auto_join": {**ctx.settings.get("auto_join"), "enabled": True, "daily_max": n}}, actor="test")


def test_auto_join_then_publish(env, monkeypatch):
    monkeypatch.delenv(PAID_KEY_ENV, raising=False)
    ctx, _, _, tmp = env
    r = JoinRunner("joined")
    pid, gid = setup(ctx, tmp, r)
    join_on(ctx)
    panel_approve(ctx, pid)
    res = pipeline.publish_post(ctx, pid)
    assert res["status"] == "published" and res["url"].endswith("/posts/5")
    prompts = [c[0][c[0].index("-p") + 1] for c in r.calls]
    assert prompts[1].startswith("Join ONE") and "Kıvılcım" in prompts[1] and "false claim" in prompts[1]
    with ctx.db.read() as c:
        g = c.execute("SELECT is_member, join_status FROM groups WHERE id=?", (gid,)).fetchone()
    assert tuple(g) == (1, "joined")


def test_auto_join_pending_waits_and_rechecks_later(env, monkeypatch):
    monkeypatch.delenv(PAID_KEY_ENV, raising=False)
    ctx, _, clock, tmp = env
    r = JoinRunner("pending")
    pid, gid = setup(ctx, tmp, r)
    join_on(ctx)
    panel_approve(ctx, pid)
    assert pipeline.publish_post(ctx, pid)["status"] == "approved"  # kept, waits for the admin
    n = len(r.calls)
    with pytest.raises(Denied, match="yönetici"):
        pipeline.publish_post(ctx, pid)
    assert len(r.calls) == n  # no agent run while waiting
    clock.t += timedelta(hours=23)  # past the 12 h recheck, inside work hours
    pipeline.publish_post(ctx, pid)
    assert len(r.calls) > n


@pytest.mark.parametrize("st", ["questions_unanswerable", "rules_forbid"])
def test_auto_join_refusals_go_to_manual(env, monkeypatch, st):
    monkeypatch.delenv(PAID_KEY_ENV, raising=False)
    ctx, _, _, tmp = env
    pid, gid = setup(ctx, tmp, JoinRunner(st))
    join_on(ctx)
    panel_approve(ctx, pid)
    assert pipeline.publish_post(ctx, pid)["status"] == "manual_queue"


def test_auto_join_security_warning_stops_platform(env, monkeypatch):
    monkeypatch.delenv(PAID_KEY_ENV, raising=False)
    ctx, _, _, tmp = env
    pid, gid = setup(ctx, tmp, JoinRunner("security_warning"))
    join_on(ctx)
    panel_approve(ctx, pid)
    assert pipeline.publish_post(ctx, pid)["status"] == "failed"
    with ctx.db.read() as c:
        assert c.execute("SELECT stopped FROM platform_state WHERE platform='facebook'").fetchone()[0]


def test_auto_join_daily_cap_and_off_by_default(env, monkeypatch):
    monkeypatch.delenv(PAID_KEY_ENV, raising=False)
    ctx, _, _, tmp = env
    r = JoinRunner("joined")
    pid, gid = setup(ctx, tmp, r)
    panel_approve(ctx, pid)
    assert pipeline.publish_post(ctx, pid)["status"] == "manual_queue"  # auto-join is off by default
    assert not any(c[0][c[0].index("-p") + 1].startswith("Join ONE") for c in r.calls)
    with pytest.raises(ValueError):
        ctx.settings.update({"auto_join": {**ctx.settings.get("auto_join"), "daily_max": 20}}, actor="panel")


def test_link_check_finds_permalink_and_waits_6h(env, monkeypatch):
    monkeypatch.delenv(PAID_KEY_ENV, raising=False)
    ctx, _, clock, tmp = env
    r = Runner({"status": "pending_review", "url": "", "note": "yönetici onayında"})
    pid, gid = setup(ctx, tmp, r)
    panel_approve(ctx, pid)
    pipeline.publish_post(ctx, pid)
    assert post_of(ctx, gid)["platform_message_id"] == "agent-pending"
    r.result = {"status": "still_pending", "url": "", "note": ""}
    assert pipeline.link_check_run(ctx)["links_pending"] == 1
    n = len(r.calls)
    pipeline.link_check_run(ctx)
    assert len(r.calls) == n  # not again within 6 h
    assert "READ ONLY" in r.calls[-1][0][r.calls[-1][0].index("-p") + 1]
    clock.t += timedelta(hours=6, minutes=1)
    r.result = {"status": "found", "url": "https://www.facebook.com/groups/1/posts/77", "note": ""}
    assert pipeline.link_check_run(ctx)["links_found"] == 1
    p = post_of(ctx, gid)
    assert p["post_url"].endswith("/posts/77") and p["platform_message_id"] == "agent"


def test_link_check_declined_and_foreign_url_ignored(env, monkeypatch):
    monkeypatch.delenv(PAID_KEY_ENV, raising=False)
    ctx, _, clock, tmp = env
    r = Runner({"status": "pending_review", "url": "", "note": ""})
    pid, gid = setup(ctx, tmp, r)
    panel_approve(ctx, pid)
    pipeline.publish_post(ctx, pid)
    r.result = {"status": "found", "url": "https://evil.example.com/x", "note": ""}
    pipeline.link_check_run(ctx)
    assert post_of(ctx, gid)["post_url"] is None
    clock.t += timedelta(hours=7)
    r.result = {"status": "declined", "url": "", "note": "reddedildi"}
    assert pipeline.link_check_run(ctx)["links_declined"] == 1
    assert post_of(ctx, gid)["status"] == "failed"


def test_activity_feed_records_steps_and_outcome(env, monkeypatch):
    monkeypatch.delenv(PAID_KEY_ENV, raising=False)
    ctx, _, _, tmp = env
    r = Runner({"status": "pending_review", "url": "", "note": ""})
    pid, gid = setup(ctx, tmp, r)
    panel_approve(ctx, pid)
    pipeline.publish_post(ctx, pid)
    with ctx.db.read() as c:
        rows = [dict(x) for x in c.execute("SELECT kind, outcome, finished_at FROM activity WHERE post_id=?", (pid,))]
    assert rows == [{"kind": "publish", "outcome": "pending_review", "finished_at": rows[0]["finished_at"]}]
    assert rows[0]["finished_at"]
    ctx.settings.update({"platform_limits": {**ctx.settings.get("platform_limits"),
                                             "facebook": {"daily": 0, "weekly": 6, "min_hours": 4.0}}}, actor="test")
    pid2, _ = make_extra(ctx)
    for _ in range(2):  # the waiting reason is shown once, not on every queue run
        with pytest.raises(Denied):
            pipeline.publish_post(ctx, pid2)
    with ctx.db.read() as c:
        assert c.execute("SELECT COUNT(*) FROM activity WHERE post_id=? AND outcome='waiting'", (pid2,)).fetchone()[0] == 1


def make_extra(ctx):
    pipeline.upsert_candidate(ctx, Candidate("facebook", "ek1", "Robotik Kodlama Ek Grup", "https://facebook.com/groups/ek1",
                                             5000, description="robotik kodlama öğretmenleri paylaşım"), "test")
    gid = group_id(ctx, "ek1")
    with ctx.db.tx() as c:
        c.execute("UPDATE groups SET activity_per_week=20 WHERE id=?", (gid,))
    pipeline.analyze_group(ctx, gid, fetch=False)
    pid = pipeline.create_post_for_group(ctx, gid)
    with ctx.db.tx() as c:
        c.execute("UPDATE posts SET text=? WHERE id=?", ("Bambaşka bir metin " + "kelime " * 60, pid))
    panel_approve(ctx, pid)
    return pid, gid


def test_describe_tool_turkish_steps():
    from kpo.platforms.browser_agent import describe_tool
    assert describe_tool({"name": CHROME_TOOLS + "__navigate", "input": {}}) == "Sayfayı açıyor"
    assert describe_tool({"name": CHROME_TOOLS + "__computer", "input": {"action": "type"}}) == "Metni yazıyor"
    assert describe_tool({"name": CHROME_TOOLS + "__file_upload", "input": {}}) == "Videoyu/görseli yüklüyor"


def test_publish_prompt_requires_verification():
    from kpo.platforms.browser_agent import PROMPT, VERIFY_STEPS
    text = PROMPT.format(platform_name="Facebook", url="https://www.facebook.com/groups/1", name="G", text="t",
                         media="", identity="Ayşe", steps="s", title_line="", override="",
                         verify=VERIFY_STEPS["facebook"].format(url_base="https://www.facebook.com/groups/1"))
    assert "https://www.facebook.com/groups/1/my_pending_content" in text and "Gönderi doğrulanamadı" in text


def test_telegram_route_uses_web_only_when_api_missing(tmp_path):
    from kpo.guard import requires_approval
    from kpo.platforms import build_adapters
    from kpo.platforms.browser_agent import open_url
    conf = {"platforms": {"telegram": {"via_agent": False}}, "browser_agent": {"identities": {"telegram": "Engin"}}}
    tg = build_adapters(str(tmp_path), lambda: conf)["telegram"]
    assert not tg.is_configured() and not hasattr(tg, "join") and not hasattr(tg, "on_step")
    conf["platforms"]["telegram"]["via_agent"] = True
    assert hasattr(tg, "join") and hasattr(tg, "find_post") and hasattr(tg, "on_step")
    tg.on_step = None
    assert tg.discover("robotik") == []
    group = {"category": "A", "official_status": "gayriresmi", "platform": "telegram"}
    assert requires_approval(group) is False and requires_approval(group, conf) is True
    assert open_url("telegram", "https://t.me/bilsemdunyasi") == "https://web.telegram.org/k/#@bilsemdunyasi"
    assert open_url("telegram", "https://t.me/+AbCdEf") == "https://t.me/+AbCdEf"


def test_rules_override_prompt_and_guard():
    from kpo.platforms.browser_agent import OVERRIDE, PROMPT, VERIFY_STEPS, JOIN_PROMPT
    base = dict(platform_name="Facebook", url="https://www.facebook.com/groups/1", name="G", text="t", media="",
                identity="Engin", steps="s", title_line="",
                verify=VERIFY_STEPS["facebook"].format(url_base="https://www.facebook.com/groups/1"))
    assert OVERRIDE not in PROMPT.format(**base, override="")
    assert OVERRIDE in PROMPT.format(**base, override=OVERRIDE + "\n")
    assert OVERRIDE in JOIN_PROMPT.format(platform_name="Facebook", url="u", name="G", profile="p", identity="Engin",
                                          override=OVERRIDE + "\n")



def test_expired_sign_in_keeps_the_post_waiting(env, monkeypatch):
    monkeypatch.delenv(PAID_KEY_ENV, raising=False)
    ctx, _, _, tmp = env
    out = json.dumps({"type": "result", "is_error": True,
                      "result": "Failed to authenticate. API Error: 401 OAuth access token has expired."})
    pid, _ = setup(ctx, tmp, Runner(stdout=out))
    panel_approve(ctx, pid)
    assert pipeline.publish_post(ctx, pid)["status"] == "approved"  # back in line, not failed
    with ctx.db.read() as c:
        assert c.execute("SELECT paused_until FROM platform_state WHERE platform='facebook'").fetchone()[0]
