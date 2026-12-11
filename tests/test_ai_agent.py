"""The AI CLI as the AI, with a fake runner instead of the real CLI (no AI call is made)."""
from kpo.agent_cli import PAID_KEY_ENV

import json
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from kpo import media, pipeline
from kpo.ai_agent import AgentBrain
from kpo.platforms.base import Candidate
from kpo.settings import DEFAULTS

from test_kpo import T0, env, group_id, post_of  # noqa: F401  (fixture reuse)

GOOD_TEXT = ("Merhaba! Kıvılcım'ı küçük bir ekip olarak biz geliştirdik. Çocuklar uygulamada blok kodlama ile "
             "sanal robotları adım adım programlıyor ve yaptıklarını hemen görüyor. Ders saatlerinde ya da evde "
             "kullanılabiliyor. Deneyen olursa dürüst geri bildiriminizi çok merak ediyoruz, neyi eksik buldunuz?")


class Runner:
    """Answers by task, found from the prompt text."""

    def __init__(self, answers=None, stdout=None):
        self.calls, self.answers, self.stdout = [], answers or {}, stdout

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        prompt = cmd[cmd.index("-p") + 1]
        if self.stdout is not None:
            return subprocess.CompletedProcess(cmd, 0, self.stdout, "")
        key = ("write" if "Write ONE short post" in prompt else "classify" if "Evaluate this online" in prompt
               else "media" if "Pick the best media" in prompt else "discover" if "Find communities" in prompt
               else "daily_analysis")
        res = self.answers.get(key, "")
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"type": "result", "is_error": False, "result": res}), "")

    def tasks(self):
        return [c[0][c[0].index("-p") + 1][:20] for c in self.calls]


def brain_on(ctx, tmp, runner, monkeypatch, **use):
    monkeypatch.delenv(PAID_KEY_ENV, raising=False)
    use_for = {"write": True, "classify": True, "media": True, "discover": True, "daily_analysis": True, **use}
    ctx.settings.update({"ai_agent": {"enabled": True, "daily_call_limit": 30, "model": "", "use_for": use_for},
                         "browser_agent": {**ctx.settings.get("browser_agent"), "cli_path": "python"}},
                        actor="test")
    ctx.brain = AgentBrain(ctx.settings.all, ctx.db, tmp / "agent", runner=runner, clock=ctx.clock)
    return ctx.brain


def add_group(ctx, ext="robotikogretmenleri", name="Robotik ve Kodlama Öğretmenleri", desc="robotik kodlama öğretmenleri paylaşım"):
    pipeline.upsert_candidate(ctx, Candidate("telegram", ext, name, f"https://t.me/{ext}", 7540, description=desc), "test")
    gid = group_id(ctx, ext)
    with ctx.db.tx() as c:
        c.execute("UPDATE groups SET activity_per_week=20 WHERE id=?", (gid,))
    return gid


def test_agent_writes_text_links_added_by_code(env, monkeypatch):
    ctx, _, _, tmp = env
    r = Runner({"write": GOOD_TEXT, "classify": '{"category":"A","official_status":"gayriresmi","reason":"uygun"}'})
    brain_on(ctx, tmp, r, monkeypatch, media=False)
    gid = add_group(ctx)
    pipeline.analyze_group(ctx, gid, fetch=False)
    pipeline.create_post_for_group(ctx, gid)
    p = post_of(ctx, gid)
    assert p["generator"] == "ai" and GOOD_TEXT in p["text"]
    assert "play.google.com" in p["text"]  # links come from code, not from the AI
    write_cmd = next(c[0] for c in r.calls if "Write ONE short post" in c[0][c[0].index("-p") + 1])
    assert write_cmd[write_cmd.index("--tools") + 1] == "" and "--chrome" not in write_cmd


def test_agent_text_with_banned_word_falls_back_to_template(env, monkeypatch):
    ctx, _, _, tmp = env
    brain_on(ctx, tmp, Runner({"write": GOOD_TEXT + " XRealm ekibi olarak garanti veriyoruz."}), monkeypatch,
             media=False, classify=False)
    gid = add_group(ctx)
    pipeline.analyze_group(ctx, gid, fetch=False)
    pipeline.create_post_for_group(ctx, gid)
    p = post_of(ctx, gid)
    assert p["generator"] == "template" and "XRealm" not in p["text"]


def test_agent_can_only_make_classification_stricter(env, monkeypatch):
    ctx, _, _, tmp = env
    brain_on(ctx, tmp, Runner({"classify": '{"category":"A","official_status":"gayriresmi","reason":"bence uygun"}'}),
             monkeypatch)
    gid = add_group(ctx, "bahisgrubu", "Bahis ve kumar kodlama", "bahis casino")
    assert pipeline.analyze_group(ctx, gid, fetch=False)["category"] == "C"
    brain_on(ctx, tmp, Runner({"classify": '{"category":"C","official_status":"gayriresmi","reason":"reklam yasak"}'}),
             monkeypatch)
    gid2 = add_group(ctx)
    assert pipeline.analyze_group(ctx, gid2, fetch=False)["category"] == "C"


def test_paid_api_key_daily_cap_and_usage_limit(env, monkeypatch):
    ctx, _, clock, tmp = env
    r = Runner({"write": GOOD_TEXT})
    b = brain_on(ctx, tmp, r, monkeypatch)
    monkeypatch.setenv(PAID_KEY_ENV, "sk-test")
    assert b.ask("write", "Write ONE short post") is None and r.calls == []
    monkeypatch.delenv(PAID_KEY_ENV)
    ctx.settings.update({"ai_agent": {**ctx.settings.get("ai_agent"), "daily_call_limit": 2}}, actor="test")
    assert b.ask("write", "Write ONE short post") and b.ask("write", "Write ONE short post")
    assert b.ask("write", "Write ONE short post") is None and len(r.calls) == 2
    clock.t += timedelta(days=1)
    lim = Runner(stdout=json.dumps({"type": "result", "is_error": True, "result": "AI usage limit reached"}))
    b.runner = lim
    assert b.ask("write", "x") is None and "duraklatıldı" in b.problem()
    assert b.ask("write", "x") is None and len(lim.calls) == 1  # paused: not called again
    clock.t += timedelta(hours=1, minutes=1)
    assert b.problem() is None


def test_hard_call_cap_cannot_be_raised(env):
    ctx, *_ = env
    with pytest.raises(ValueError):
        ctx.settings.update({"ai_agent": {**ctx.settings.get("ai_agent"), "daily_call_limit": 500}}, actor="panel")


def make_media(tmp):
    d = tmp / "m"
    d.mkdir()
    for n, size in [("Kivilcim_TR_Dikey_1080x1920.mp4", 1), ("Kivilcim_TR_Yatay_1920x1080.mp4", 1),
                    ("Kapak_TR_1280x720.jpg", 1), ("Big_TR_Dikey_1080x1920.mp4", 60)]:
        (d / n).write_bytes(b"0" * size * 1024 * 1024)
    return str(d)


def test_media_format_per_platform(tmp_path):
    s = {**DEFAULTS, "media_dirs": [make_media(tmp_path)]}
    name = lambda p: Path(p).name if p else None
    assert name(media.pick(s, "telegram", "tr", None)) == "Kivilcim_TR_Dikey_1080x1920.mp4"   # Big one > 50 MB
    assert name(media.pick(s, "linkedin", "tr", None)) == "Kivilcim_TR_Yatay_1920x1080.mp4"
    assert media.pick(s, "reddit", "tr", None) is None
    s2 = {**s, "media_format": {**s["media_format"], "telegram": "image"}}
    assert name(media.pick(s2, "telegram", "tr", None)) == "Kapak_TR_1280x720.jpg"
    s3 = {**s, "media_format": {**s["media_format"], "discord": "video_vertical"}}
    for m in media.candidates(s3, "discord", "tr"):
        assert m["bytes"] <= 10 * 1024 * 1024


def test_agent_media_choice_validated(env, monkeypatch):
    ctx, _, _, tmp = env
    ctx.settings.update({"media_dirs": [make_media(tmp)]}, actor="test")
    r = Runner({"write": GOOD_TEXT, "media": '{"index": 99, "reason": "x"}'})
    brain_on(ctx, tmp, r, monkeypatch, classify=False)
    gid = add_group(ctx)
    pipeline.analyze_group(ctx, gid, fetch=False)
    pipeline.create_post_for_group(ctx, gid)
    assert Path(post_of(ctx, gid)["media_path"]).name == "Kivilcim_TR_Dikey_1080x1920.mp4"  # bad index -> rules
    cands = media.candidates(ctx.settings.all(), "telegram", "tr")
    idx = next(i for i, m in enumerate(cands) if m["name"].startswith("Kapak"))
    r.answers["media"] = json.dumps({"index": idx, "reason": "resmi görünen grup"})
    pipeline.create_post_for_group(ctx, gid, seed_offset=1)
    assert Path(post_of(ctx, gid)["media_path"]).name.startswith("Kapak")


def test_agent_discovery_read_only_and_filtered(env, monkeypatch):
    ctx, _, _, tmp = env
    found = [{"name": "Robotik Kodlama Öğretmenleri", "url": "https://www.facebook.com/groups/robotikkod?ref=x",
              "members": 1200, "description": "öğretmen grubu", "language": "tr"},
             {"name": "Kötü", "url": "https://evil.example.com/groups/x", "members": 5, "description": "", "language": "tr"}]
    r = Runner({"discover": json.dumps(found)})
    brain_on(ctx, tmp, r, monkeypatch)
    plats = ctx.settings.get("platforms")
    plats["facebook"] = {**plats["facebook"], "enabled": True, "discovery": True, "via_agent": True}
    ctx.settings.update({"platforms": plats}, actor="test")
    pipeline.discovery_run(ctx)
    with ctx.db.read() as c:
        rows = c.execute("SELECT url, source FROM groups WHERE platform='facebook'").fetchall()
    assert [tuple(x) for x in rows] == [("https://www.facebook.com/groups/robotikkod", "ai:robotik kodlama")]
    cmd = next(c[0] for c in r.calls if "Find communities" in c[0][c[0].index("-p") + 1])
    assert "--chrome" in cmd and "Bash" in cmd[cmd.index("--disallowedTools"):]
    assert "Never join" in cmd[cmd.index("-p") + 1]


def test_daily_report_gets_agent_analysis(env, monkeypatch):
    ctx, _, _, tmp = env
    r = Runner({"daily_analysis": "Veri henüz az; yarın veli gruplarında dikey video deneyin."})
    brain_on(ctx, tmp, r, monkeypatch)
    text = pipeline.report_run(ctx)
    assert "## Yapay zekâ analizi" in text and "dikey video" in text
    prompt = r.calls[-1][0][r.calls[-1][0].index("-p") + 1]
    assert "Never invent numbers" in prompt and '"spent_tl": 0' in prompt


def test_agent_off_means_no_calls(env, monkeypatch):
    ctx, _, _, tmp = env
    r = Runner({"write": GOOD_TEXT})
    b = brain_on(ctx, tmp, r, monkeypatch)
    ctx.settings.update({"ai_agent": {**ctx.settings.get("ai_agent"), "enabled": False}}, actor="test")
    gid = add_group(ctx)
    pipeline.analyze_group(ctx, gid, fetch=False)
    pipeline.create_post_for_group(ctx, gid)
    pipeline.report_run(ctx)
    assert r.calls == [] and post_of(ctx, gid)["generator"] == "template" and b.status()["enabled"] is False
