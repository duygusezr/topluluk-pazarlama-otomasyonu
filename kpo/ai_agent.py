"""the AI CLI as the system's AI ("brain"): writes post texts, gives a stricter second opinion on
groups, picks the fitting video/image, finds new communities (read-only, in Chrome) and writes the
daily analysis.

What it can NOT do (enforced in code, not by the prompt):
- publish or approve anything: its output only becomes a draft that goes through guard.authorize;
- change settings, limits, banned words or the approval rule: it has no tools in text tasks
  (`--tools ""`, no MCP) and nothing it returns is written to settings;
- loosen a group's category: classifier.stricter() only accepts stricter answers;
- add links or claims: code appends links and content.validate() rejects claim patterns;
- spend money: refuses to run when the paid API key variable is set, stops for the day at
  its own call cap and pauses for an hour when the subscription usage limit is hit.
Every failure falls back to the template writer / keyword rules, so the system keeps working."""
from __future__ import annotations
from .agent_cli import PAID_KEY_ENV

import json
import logging
import os
import re
import shutil
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import quote_plus, urlparse

from .db import DB, now_iso, parse_iso

from .agent_cli import CHROME_TOOLS, find_cli as _find_cli

log = logging.getLogger("kpo.agent")

MAX_CALLS_PER_DAY_HARD = 100
USAGE_LIMIT_WORDS = ("usage limit", "limit reached", "hit your limit", "out of extra usage")
JSON_RE = re.compile(r"\{.*\}|\[.*\]", re.S)
_LOCK = threading.Lock()

SEARCH_URLS = {
    "facebook": "https://www.facebook.com/search/groups/?q={q}",
    "linkedin": "https://www.linkedin.com/search/results/groups/?keywords={q}",
    "reddit": "https://www.reddit.com/search/?q={q}&type=communities",
    "discord": "https://disboard.org/search?keyword={q}",
    "telegram": "https://tgstat.com/search?q={q}",  # public directory of Telegram channels/groups
}


def find_cli(conf: dict) -> str | None:
    return _find_cli(conf.get("cli_path") or "")


def extract_json(text: str):
    m = JSON_RE.search(text or "")
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


class AgentBrain:
    def __init__(self, settings_fn: Callable[[], dict], db: DB, workdir: str | Path,
                 runner: Callable[..., subprocess.CompletedProcess] | None = None,
                 clock: Callable[[], datetime] | None = None):
        self.settings_fn = settings_fn
        self.db = db
        self.workdir = Path(workdir)
        self.runner = runner or subprocess.run
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    # ---------- state ----------
    def conf(self) -> dict:
        return self.settings_fn().get("ai_agent", {})

    def uses(self, task: str) -> bool:
        c = self.conf()
        return bool(c.get("enabled") and c.get("use_for", {}).get(task))

    def _get(self, key: str) -> str | None:
        with self.db.read() as c:
            r = c.execute("SELECT value FROM strategy WHERE key=?", (key,)).fetchone()
        return r["value"] if r else None

    def _set(self, key: str, value: str) -> None:
        with self.db.tx() as c:
            c.execute("INSERT INTO strategy(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
                      "value=excluded.value, updated_at=excluded.updated_at", (key, value, now_iso()))

    def _day_key(self) -> str:
        return "agent_calls:" + self.clock().date().isoformat()

    def calls_today(self) -> int:
        return int(self._get(self._day_key()) or 0)

    def status(self) -> dict:
        problem = self.problem()
        paused = self._get("agent_paused_until")
        return {"enabled": bool(self.conf().get("enabled")), "ready": problem is None, "problem": problem,
                "calls_today": self.calls_today(), "call_limit": self.limit(), "paused_until": paused}

    def limit(self) -> int:
        return min(int(self.conf().get("daily_call_limit", 30)), MAX_CALLS_PER_DAY_HARD)

    def problem(self) -> str | None:
        if not self.conf().get("enabled"):
            return "Yapay zekâ ajanı kapalı"
        if os.environ.get(PAID_KEY_ENV):
            return "Ücretli API anahtarı tanımlı: ücretli API'ye düşer, 0 TL kuralı gereği kullanılmıyor"
        if not find_cli(self.settings_fn().get("browser_agent", {})):
            return "Yapay zekâ komut satırı aracı bulunamadı"
        paused = parse_iso(self._get("agent_paused_until") or "")
        if paused and paused > self.clock():
            return f"Yapay zekâ kullanım limiti doldu, {paused.isoformat(timespec='minutes')} UTC'ye kadar duraklatıldı"
        if self.calls_today() >= self.limit():
            return f"Bugünkü yapay zekâ çağrı sınırı doldu ({self.limit()})"
        return None

    # ---------- one call ----------
    def ask(self, task: str, prompt: str, chrome: bool = False, timeout_min: int = 5) -> str | None:
        """Returns the agent's final text, or None (caller falls back). Never raises."""
        if not self.uses(task) or self.problem():
            return None
        conf = self.conf()
        cli = find_cli(self.settings_fn().get("browser_agent", {}))
        cmd = [cli, "-p", prompt, "--output-format", "json", "--no-session-persistence"]
        if chrome:
            cmd += ["--chrome", "--allowedTools", CHROME_TOOLS, "ToolSearch",
                    "--disallowedTools", "Bash", "PowerShell", "Edit", "Write", "NotebookEdit", "WebFetch",
                    "WebSearch", "Agent", "Task", "Workflow"]
        else:
            cmd += ["--tools", "", "--strict-mcp-config"]
        if conf.get("model"):
            cmd += ["--model", conf["model"]]
        self.workdir.mkdir(parents=True, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if k != PAID_KEY_ENV}
        self._set(self._day_key(), str(self.calls_today() + 1))
        try:
            with _LOCK:
                proc = self.runner(cmd, cwd=str(self.workdir), capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", timeout=timeout_min * 60, env=env)
        except Exception as e:  # timeout, missing binary...
            log.warning("Yapay zekâ çağrısı başarısız (%s): %s", task, e)
            return None
        out = (proc.stdout or "").strip()
        try:
            data = json.loads(out.splitlines()[-1]) if out else {}
        except json.JSONDecodeError:
            data = {"result": out}
        result = str(data.get("result") or "")
        low = (result + "\n" + (proc.stderr or "")).casefold()
        if any(w in low for w in USAGE_LIMIT_WORDS):
            until = (self.clock() + timedelta(hours=1)).isoformat(timespec="seconds")
            self._set("agent_paused_until", until)
            log.warning("Yapay zekâ kullanım limiti: %s'e kadar duraklatıldı", until)
            return None
        if data.get("is_error") or proc.returncode not in (0, None):
            log.warning("Yapay zekâ hata döndürdü (%s): %s", task, result[:200])
            return None
        return result.strip() or None

    # ---------- tasks ----------
    def write_post(self, group: dict, lang: str, facts: list[str], banned: list[str], previous: list[str],
                   strategy: dict | None, problems: list[str] | None = None) -> str | None:
        recent = (group.get("recent_text") or "")[:1200]
        rules = (group.get("rules_text") or "")[:800]
        best = ", ".join(f"{k}={v}" for k, v in (strategy or {}).items() if k.startswith("best_"))[:300]
        prev = "\n---\n".join(p[:400] for p in previous[-4:])
        prompt = f"""Write ONE short post for an online community. Output ONLY the post text, nothing else.

Language: {"Turkish" if lang == "tr" else "English"}
Platform: {group.get("platform")}
Community: {group.get("name")} (audience: {group.get("audience")}, members: {group.get("members")})
Community description: {(group.get("description") or "")[:500]}
Community rules: {rules}
How people write there (recent messages, for tone only): {recent}
What worked before (measured): {best or "no data yet"}

The app is Kıvılcım, a robotics/coding education app. Use ONLY these facts; invent no numbers, results,
awards, user stories, testimonials or personal experiences:
{chr(10).join("- " + f for f in facts)}

Rules:
- Say clearly that we (a small team) built the app. Do not pretend to be a parent, teacher or user.
- Natural, friendly, not salesy; 60-130 words; fit the community's tone; end by asking for honest feedback.
- No links, no hashtags, no emojis spam (max 2 emojis), no ALL CAPS.
- Never use these words: {", ".join(banned)}
- Must be clearly different from these earlier posts (do not reuse their sentences):
{prev or "(none)"}
{("Your previous attempt was rejected for: " + "; ".join(problems)) if problems else ""}"""
        out = self.ask("write", prompt)
        if not out:
            return None
        out = out.strip().strip('"').strip()
        return out if 80 <= len(out) <= 1300 else None

    def classify(self, group: dict) -> dict | None:
        prompt = ("Evaluate this online community for posting about a children's robotics/coding education app. "
                  "Return ONLY JSON: {\"category\":\"A|B|C\",\"official_status\":\"gayriresmi|resmi|kurumsal|belirsiz\","
                  "\"reason\":\"short Turkish reason\"}. C: promotion forbidden, irrelevant, spam, paid promotion. "
                  "B: official institution, school, university, municipality, company, or if unsure. "
                  "A: informal and about children/teachers/parents/robotics/coding/electronics.\n"
                  f"Platform: {group.get('platform')}\nName: {group.get('name')}\n"
                  f"Description: {(group.get('description') or '')[:800]}\nRules: {(group.get('rules_text') or '')[:1200]}\n"
                  f"Recent messages: {(group.get('recent_text') or '')[:800]}")
        data = extract_json(self.ask("classify", prompt) or "")
        return data if isinstance(data, dict) else None

    def choose_media(self, group: dict, lang: str, preferred: str, items: list[dict]) -> str | None:
        if not items:
            return None
        listing = "\n".join(f"{i}: {m['name']} | {m['kind']} | {m.get('orientation') or '?'} | {m.get('lang') or '?'} | "
                            f"{m['bytes'] / 1048576:.1f} MB" for i, m in enumerate(items[:40]))
        prompt = (f"Pick the best media file for a post in this community. Preferred format for "
                  f"{group.get('platform')}: {preferred} (video_vertical = 9:16 Reels, video_horizontal = 16:9). "
                  f"Post language: {lang}. Audience: {group.get('audience')}. Community: {group.get('name')}.\n"
                  "Prefer the preferred format and the post language; a short Reels cut suits mobile feeds; "
                  "a cover image suits text-heavy or official-looking groups.\n"
                  f"Files (index: name | kind | orientation | language | size):\n{listing}\n"
                  "Return ONLY JSON: {\"index\": <number or null for no media>, \"reason\": \"short Turkish reason\"}")
        data = extract_json(self.ask("media", prompt) or "")
        if not isinstance(data, dict) or "index" not in data:
            return None
        i = data.get("index")
        if i is None:
            return ""
        return items[i]["path"] if isinstance(i, int) and 0 <= i < len(items[:40]) else None

    def discover(self, platform: str, keyword: str, max_results: int = 8) -> list[dict]:
        url = SEARCH_URLS[platform].format(q=quote_plus(keyword))
        tg = ("\nFor Telegram: list only groups/chats where members can write (not broadcast-only channels) when "
              "the directory shows it; give the url as https://t.me/<username>.") if platform == "telegram" else ""
        prompt = f"""Find communities in the user's own Chrome via the Chrome browser tools. READ ONLY.
Load the Chrome browser tools with ToolSearch, call tabs_context, open this search page in a NEW tab: {url}
List up to {max_results} communities (groups / subreddits / servers) that are about: robotics, coding, STEM,
electronics, teachers, parents, children's education. Skip anything with gambling, adult, crypto, buy/sell.
Never join, never click join/request, never answer questions, never message anyone, never post.
If a captcha, security check, login wall or warning appears, stop and return [].
Close the tab you opened. Return ONLY a JSON list:
[{{"name": "...", "url": "full community URL", "members": <number or null>, "description": "what the page shows, short",
"language": "tr|en|null", "public": true|false}}]{tg}"""
        data = extract_json(self.ask("discover", prompt, chrome=True, timeout_min=8) or "")
        out = []
        for d in data if isinstance(data, list) else []:
            u = str(d.get("url") or "")
            host = urlparse(u).netloc.casefold()
            ok_host = {"facebook": "facebook.com", "linkedin": "linkedin.com", "reddit": "reddit.com", "telegram": "t.me",
                       "discord": ("discord.gg", "discord.com", "disboard.org")}[platform]
            if not u.startswith("https://") or not host.endswith(ok_host):
                continue
            out.append({"name": str(d.get("name") or "")[:200], "url": u.split("?")[0],
                        "members": d.get("members") if isinstance(d.get("members"), int) else None,
                        "description": str(d.get("description") or "")[:800],
                        "language": d.get("language") if d.get("language") in ("tr", "en") else None})
        return out[:max_results]

    def daily_analysis(self, facts: dict) -> str | None:
        prompt = f"""You are the analyst of a small team's free, manual-approval marketing system for the Kıvılcım app.
Below are the ONLY numbers that exist. Write a short daily analysis in Turkish markdown (max 250 words):
1) what the data shows, 2) what worked / did not, 3) 3 concrete suggestions for tomorrow
(which audiences, platforms, post styles, video vs image, posting hours).
Never invent numbers, reach, clicks or downloads that are not below; if data is too thin, say so plainly.
Suggestions are advice for the human; do not suggest spending money, ads, paid tools, fake accounts,
bulk DMs, or bypassing any platform rule or limit.
DATA (JSON):
{json.dumps(facts, ensure_ascii=False, default=str)[:6000]}"""
        return self.ask("daily_analysis", prompt, timeout_min=5)
