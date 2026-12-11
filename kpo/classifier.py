"""Group analysis: audience, language, official status, promo rules, 0-100 score, A/B/C category.

Rules are deterministic and authoritative. An optional LLM may only make a decision
stricter (e.g. A->B or ->C), never looser."""
from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass


def norm(text: str | None) -> str:
    text = (text or "").casefold()
    text = text.replace("ı", "i").replace("İ".casefold(), "i")
    text = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in text if not unicodedata.combining(ch))


AUDIENCE_KEYWORDS: dict[str, list[str]] = {
    "bt_ogretmen": ["bilisim teknolojileri", "bilisim ogretmen", "bote", "bt ogretmen", "computer science teacher",
                    "cs teacher", "ict teacher"],
    "robotik_egitmen": ["robotik kodlama", "robotik egitim", "kodlama ogretmen", "robotics teacher",
                        "robotics education", "maker ogretmen", "atolye egitmen", "steam"],
    "ogretmen": ["ogretmen", "ogretmenler", "sinif ogretmen", "teacher", "teachers", "educator", "hocalar"],
    "veli": ["veli", "anne", "anneler", "baba", "ebeveyn", "parent", "parents", "mom", "moms", "homeschool",
             "evde egitim", "lgs", "bilsem"],
    "cocuk_gelisimi": ["cocuk gelisim", "child development", "okul oncesi", "preschool", "early childhood"],
    "arduino": ["arduino", "esp32", "elektronik", "electronics", "devre", "raspberry", "maker", "iot"],
    "stem": ["stem", "fen bilim", "bilim", "science", "tubitak", "deneyap", "scientix"],
    "ogrenci": ["ogrenci", "student", "universite", "university", "lise", "kulup", "club", "muhendislik"],
    "yazilim": ["yazilim", "kodlama", "programlama", "developer", "programming", "python", "flutter", "coding"],
    "egitim_teknolojisi": ["egitim teknoloji", "edtech", "dijital egitim", "online egitim", "e-learning"],
    "ucretsiz_kaynak": ["ucretsiz kaynak", "free resources", "materyal paylasim", "etkinlik paylasim", "kaynak paylasim"],
}

# How directly each audience can turn into users of a kids/teen robotics-learning app.
AUDIENCE_PRIORITY = {"veli": 20, "robotik_egitmen": 20, "bt_ogretmen": 20, "ogretmen": 16, "stem": 16,
                     "arduino": 15, "cocuk_gelisimi": 13, "ogrenci": 12, "egitim_teknolojisi": 12,
                     "ucretsiz_kaynak": 10, "yazilim": 8}

OFFICIAL_PATTERNS = [r"mudurlugu", r"\bbelediye", r"universitesi\b", r"\bokulu\b", r"\blisesi\b", r"\bortaokulu\b",
                     r"\bilkokulu\b", r"bakanligi", r"valiligi", r"\bresmi\b", r"official", r"\buniversity\b",
                     r"school district", r"ministry", r"municipality", r"kaymakamligi"]
UNCERTAIN_PATTERNS = [r"\bmeb\b", r"tubitak", r"scientix", r"\bdeneyap\b", r"\bkulubu\b", r"\bdernegi\b",
                      r"\bvakfi\b", r"\bclub\b", r"\bfakultesi\b"]
CORPORATE_PATTERNS = [r"\bltd\b", r"a\.s\.", r"\bsirketi\b", r"bayilik", r"satis temsilci", r"\binc\b", r"\bgmbh\b",
                      r"\bmagaza", r"\bstore\b"]
NO_PROMO_PATTERNS = [r"reklam\w* (yapmak |paylasmak )?yasak", r"reklam (ve|veya) tanitim yasak", r"tanitim yasak",
                     r"reklam yapan", r"no (self[- ]?)?promo", r"no advertis", r"no spam", r"advertising is not allowed",
                     r"firma reklami yasak", r"link (atmak|paylasmak) yasak", r"reklam icerikli",
                     r"gruplar ve/veya kanallarin reklamini", r"konularla alakasiz"]
PAID_PROMO_PATTERNS = [r"reklam (ve|&) isbirligi icin @", r"reklam icin @", r"for ads? contact", r"paid promotion",
                       r"ucretli reklam", r"reklam verm(ek|e) icin"]
PROMO_OK_PATTERNS = [r"link paylasim", r"proje(nizi|lerinizi)? paylas", r"paylasim (amacli|platformu|grubu)",
                     r"share your (project|app)", r"self[- ]?promotion (allowed|welcome)", r"tanitim serbest",
                     r"uygulama(nizi|larinizi) paylas"]
OFFTOPIC_PATTERNS = [r"kumar", r"bahis", r"casino", r"crypto", r"kripto", r"\+18", r"toptan", r"wholesale",
                     r"ikinci el", r"2\.? ?el", r"indirim", r"emlak", r"borsa", r"hisse", r"sinyal"]

TR_HINT = re.compile(r"[çğıöşü]|\b(ve|bir|icin|ile|grubu|ogretmen)\b")


@dataclass
class Analysis:
    audience: str | None
    language: str
    official_status: str
    promo_allowed: int | None
    paid_promo: int
    relevance: int
    score: int
    category: str
    status: str
    reason: str


def _any(patterns, text):
    return any(re.search(p, text) for p in patterns)


def detect_language(*texts: str | None) -> str:
    raw = " ".join(t or "" for t in texts)
    return "tr" if TR_HINT.search(raw.casefold()) else "en"


def analyze(group: dict, blacklist_keywords: list[str] | None = None) -> Analysis:
    name_desc = norm(" ".join(filter(None, [group.get("name"), group.get("description")])))
    rules = norm(group.get("rules_text"))
    recent = norm(group.get("recent_text"))
    everything = " ".join([name_desc, rules])

    language = group.get("language") or detect_language(group.get("name"), group.get("description"), group.get("rules_text"))

    hits = {aud: sum(1 for kw in kws if kw in name_desc) for aud, kws in AUDIENCE_KEYWORDS.items()}
    audience = None
    if any(hits.values()):
        audience = max(hits, key=lambda a: (hits[a], AUDIENCE_PRIORITY[a]))
    relevance = min(40, 15 * hits.get(audience, 0) + (10 if audience else 0)) if audience else 0

    if _any(OFFICIAL_PATTERNS, name_desc):
        official = "resmi"
    elif _any(CORPORATE_PATTERNS, name_desc):
        official = "kurumsal"
    elif _any(UNCERTAIN_PATTERNS, name_desc):
        official = "belirsiz"
    else:
        official = "gayriresmi"

    paid = 1 if _any(PAID_PROMO_PATTERNS, everything) else 0
    if _any(NO_PROMO_PATTERNS, rules):
        promo = 0
    elif _any(PROMO_OK_PATTERNS, everything) or ("play.google.com" in recent or "apps.apple.com" in recent):
        promo = 1
    else:
        promo = None

    members = group.get("members") or 0
    size_pts = min(15, int(math.log10(members + 1) * 3.5)) if members else 0
    act = group.get("activity_per_week")
    act_pts = 0 if act is None else (15 if act >= 20 else 10 if act >= 5 else 5 if act >= 1 else 0)
    promo_pts = {1: 10, None: 4, 0: 0}[promo]
    score = relevance + (AUDIENCE_PRIORITY.get(audience, 0) if audience else 0) + size_pts + act_pts + promo_pts
    score = max(0, min(100, score))

    blk = [norm(k) for k in (blacklist_keywords or [])]
    reasons = []
    category = "A"
    if group.get("blacklisted"):
        category, reasons = "C", ["kara listede"]
    elif group.get("kind") == "channel" or group.get("can_send_messages") is False:
        category, reasons = "C", ["kanal ya da yazma izni yok (yalnızca yönetici paylaşır)"]
    elif _any(OFFTOPIC_PATTERNS, name_desc) or any(k and k in name_desc for k in blk):
        category, reasons = "C", ["konu dışı / yasaklı kelime"]
    elif not audience:
        category, reasons = "C", ["Kıvılcım ile ilgisiz"]
    elif paid:
        category, reasons = "C", ["tanıtım ücretli (0 TL kuralı)"]
    elif promo == 0:
        category, reasons = "C", ["grup kuralları tanıtımı yasaklıyor"]
    elif act is not None and act == 0:
        category, reasons = "C", ["son 7 günde hiç mesaj yok"]
    elif score < 40:
        category, reasons = "C", [f"uygunluk puanı düşük ({score})"]
    elif official != "gayriresmi":
        category, reasons = "B", [f"resmî durumu: {official} → onay gerekli"]
    else:
        reasons = ["gayriresmî, ilgili" + ("" if promo == 1 else "; tanıtım kuralı belirsiz")]

    status = {"A": "Paylaşıma hazır", "B": "Onay bekliyor", "C": "Grup kuralları nedeniyle uygun değil"}[category]
    return Analysis(audience, language, official, promo, paid, relevance, score, category, status, "; ".join(reasons))


def stricter(base: Analysis, llm: dict | None) -> Analysis:
    """Merge an LLM opinion: only allowed to tighten the decision."""
    if not llm:
        return base
    order = {"A": 0, "B": 1, "C": 2}
    cat = llm.get("category")
    if cat in order and order[cat] > order[base.category]:
        base.category = cat
        base.status = {"B": "Onay bekliyor", "C": "Grup kuralları nedeniyle uygun değil"}[cat]
        base.reason += f"; yapay zekâ daha sıkı: {llm.get('reason', '')}"[:300]
    if llm.get("official_status") in {"resmi", "kurumsal", "belirsiz"} and base.official_status == "gayriresmi":
        base.official_status = llm["official_status"]
        if base.category == "A":
            base.category, base.status = "B", "Onay bekliyor"
    return base
