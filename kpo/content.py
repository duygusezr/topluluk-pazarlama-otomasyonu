"""Per-group post generation.

Two generators:
- "ollama": a local LLM (free) writes the text from a fixed fact sheet.
- "template": a combinatorial writer with audience-specific parts (used when no LLM is installed,
  or when the LLM output fails validation).
Every output is validated: discloses that we built it, no banned words / unverified claims,
not a near-copy of an earlier post. Store links are appended by code, never by the model."""
from __future__ import annotations

import difflib
import hashlib
import json
import random
import re

import httpx

# Only facts that the published store texts state. Nothing else may be claimed.
FACTS = {
    "tr": [
        "Robotik, elektronik, kodlama ve yapay zekâyı kısa dersler, sanal laboratuvarlar ve atölyelerle anlatıyor.",
        "Fiziksel malzeme gerekmeden telefonda Arduino tarzı devre kurup çalıştırabiliyorsunuz.",
        "Blok kodla başlanıyor, kodun C++ karşılığı da anında görünüyor.",
        "Drone tasarlama ve kendi işlemcini oluşturma atölyeleri var.",
        "Öğretmen tek bir kodla sınıfta canlı yarışma başlatabiliyor.",
        "İçinde 9 aşama, 50 atölye, 250 ders ve 18 laboratuvar var.",
        "Çocuk, genç, üniversite ve yetişkin için 4 ayrı seviye var.",
        "Türkçe ve İngilizce kullanılabiliyor, internetsiz de çalışıyor.",
        "Ücretsiz başlanabiliyor.",
    ],
    "en": [
        "It teaches robotics, electronics, coding and AI through short lessons, virtual labs and workshops.",
        "You can build and run Arduino-style circuits on a phone with no hardware.",
        "Learners start with blocks and see the matching C++ code live.",
        "There are workshops for designing a drone and building your own processor.",
        "A teacher can start a live classroom quiz with a single code.",
        "It has 9 stages, 50 workshops, 250 lessons and 18 labs.",
        "There are 4 levels: kids, teens, university and adults.",
        "It works in English and Turkish, and offline.",
        "It is free to start.",
    ],
}

CLAIM_PATTERNS = [r"%\s?\d", r"\d+\s?%", r"kanıtlan", r"bilimsel olarak", r"garanti", r"proven", r"guarantee",
                  r"araştırmalar gösteriyor", r"studies show", r"en iyi", r"the best", r"\bbinlerce\b",
                  r"thousands of (users|kids|students)", r"çocuğum", r"my (son|daughter|kid)"]
DISCLOSURE = {"tr": ["ekip olarak", "geliştirdik", "yaptık", "biz geliştirdik"],
              "en": ["we built", "we made", "our team", "we developed"]}

# ---------- template writer ----------
T = {
    "tr": {
        "greet": {
            "veli": ["Merhaba anneler, babalar 🌸", "Selam değerli veliler 🙂", "Merhaba herkese 🌼"],
            "ogretmen": ["Merhaba hocalarım, kolay gelsin 🙂", "Değerli öğretmenlerim merhaba 🌱", "Merhaba hocam, iyi çalışmalar 🙂"],
            "bt_ogretmen": ["Merhaba BT hocalarım 🙂", "Bilişim öğretmenlerimize selam, kolay gelsin 💻"],
            "robotik_egitmen": ["Merhaba robotik hocaları 🤖", "Atölye eğitmenlerine selam 🙂", "Merhaba arkadaşlar, kolay gelsin 🤖"],
            "arduino": ["Selam makerlar 🔌", "Merhaba arkadaşlar ⚡", "Selam Arduino severler 🙂"],
            "ogrenci": ["Selam arkadaşlar 👋", "Merhaba herkese 🚀"],
            "cocuk_gelisimi": ["Merhaba herkese 🌱", "Selamlar 🙂"],
            "default": ["Merhaba herkese 👋", "Selam arkadaşlar 🙂"],
        },
        "intro": [
            "Küçük bir ekip olarak Kıvılcım adında bir uygulama geliştirdik, burada da paylaşmak istedim.",
            "Ekip olarak uzun süredir üzerinde çalıştığımız Kıvılcım'ı yayına aldık.",
            "Kıvılcım diye bir mobil eğitim uygulaması geliştirdik, bu grubun ilgisini çekebilir diye düşündüm.",
        ],
        "hook": {
            "veli": ["Çocuklar telefon ve tablet başında vakit geçiriyorsa, o süre robotik ve kodlama öğrenerek de geçebilir.",
                     "Ekran süresini oyun yerine bir şey üreterek geçirmek isteyen çocuklar için yaptık.",
                     "Çocukların teknolojiyle sadece tüketici olarak değil, üreterek tanışması için yaptık."],
            "ogretmen": ["Algoritmik düşünme ve problem çözme etkinliklerine sınıfta destek olabilecek bir araç arayanlar için hazırladık.",
                         "Uygulamalı STEM etkinliklerini malzeme sıkıntısı olmadan yapabilmek için hazırladık.",
                         "Öğrencilerin aktif katıldığı, deneyerek öğrendiği dersler için düşündük."],
            "bt_ogretmen": ["Kodlama ve robotik kazanımlarını laboratuvar imkânı olmayan okullarda da işleyebilmek için hazırladık.",
                            "Blok tabanlı kodlamadan metin tabanlı koda geçişi göstermek için hazırladık."],
            "robotik_egitmen": ["Her öğrenciye kit yetmediğinde ya da atölye öncesi ön hazırlık için işe yarayabilir.",
                                "Devreyi fiziksel olarak kurmadan önce sanal ortamda denemek için de kullanılabilir."],
            "arduino": ["Breadboard, LED, direnç almadan önce devreyi sanalda kurup kodlamak isteyenler için hazırladık.",
                        "Elinde kart olmayan ya da yeni başlayan biri için Arduino'ya sanal bir giriş olarak düşündük."],
            "ogrenci": ["Robotik, elektronik, drone ve yazılıma uygulamalı başlamak isteyenler için hazırladık.",
                        "Teoride kalmadan, deneyerek robotik ve kodlama öğrenmek isteyenler için hazırladık."],
            "cocuk_gelisimi": ["Yaşa uygun seviyelerle, deneme-yanılma ve problem çözme odaklı etkinlikler hazırladık.",
                               "Teknolojiyi üretken şekilde kullanmayı küçük adımlarla öğreten etkinlikler hazırladık."],
            "default": ["Robotik, elektronik ve kodlamayı uygulamalı öğrenmek isteyenler için hazırladık."],
        },
        "feature_pick": {
            "veli": [1, 2, 6, 7, 8], "ogretmen": [4, 2, 6, 7, 5], "bt_ogretmen": [2, 1, 4, 5, 7],
            "robotik_egitmen": [1, 2, 3, 4, 5], "arduino": [1, 2, 7, 0], "ogrenci": [3, 1, 2, 5, 7],
            "cocuk_gelisimi": [6, 2, 8, 7], "default": [0, 1, 2, 7, 8],
        },
        "ask": [
            "Deneyen olursa görüşlerinizi çok merak ediyoruz, eksik gördüğünüz her şeyi yazabilirsiniz 🙏",
            "Özellikle eleştirilerinize ihtiyacımız var; nerede zorlandığınızı yazarsanız düzeltiriz 🙏",
            "Kullanan olursa geri bildirimlerinizi bekliyoruz, beğenmediğiniz yerleri de söyleyin 🙂",
        ],
        "links": "Android: {android}\niPhone: {ios_tr}",
    },
    "en": {
        "greet": {
            "veli": ["Hi parents 👋", "Hello everyone 🌼"], "ogretmen": ["Hi teachers 🙂", "Hello educators 👋"],
            "bt_ogretmen": ["Hi CS teachers 💻"], "robotik_egitmen": ["Hi robotics folks 🤖"],
            "arduino": ["Hey makers 🔌", "Hi everyone ⚡"], "ogrenci": ["Hey everyone 🚀"],
            "cocuk_gelisimi": ["Hello everyone 🌱"], "default": ["Hi everyone 👋"],
        },
        "intro": ["We're a small team and we built an app called Kıvılcım, so I wanted to share it here.",
                  "Our team just released Kıvılcım, a learning app we've been working on for a long time."],
        "hook": {
            "veli": ["If kids are spending time on phones and tablets anyway, that time can go into robotics and coding.",
                     "We made it so kids can create with technology instead of only consuming it."],
            "ogretmen": ["It's meant to support computational thinking and problem-solving activities in class.",
                         "We built it for hands-on STEM activities without needing a box of kits."],
            "bt_ogretmen": ["It helps show the jump from block coding to real text code."],
            "robotik_egitmen": ["Useful when there aren't enough kits for everyone, or as prep before a workshop."],
            "arduino": ["For anyone who wants to wire and code a circuit virtually before buying parts."],
            "ogrenci": ["For anyone who wants a hands-on start in robotics, electronics, drones and coding."],
            "cocuk_gelisimi": ["Activities come in age-appropriate levels and focus on trial-and-error problem solving."],
            "default": ["It's for anyone who wants to learn robotics, electronics and coding hands-on."],
        },
        "feature_pick": {
            "veli": [1, 2, 6, 7, 8], "ogretmen": [4, 2, 6, 7], "bt_ogretmen": [2, 1, 4, 7],
            "robotik_egitmen": [1, 2, 3, 4], "arduino": [1, 2, 7], "ogrenci": [3, 1, 2, 7],
            "cocuk_gelisimi": [6, 2, 8], "default": [0, 1, 2, 7, 8],
        },
        "ask": ["If you try it, we'd really like your honest feedback 🙏",
                "Any criticism is welcome, tell us where it falls short 🙂"],
        "links": "Android: {android}\niOS: {ios}",
    },
}


def content_hash(text: str, media: str | None) -> str:
    return hashlib.sha256(f"{text}\n{media or ''}".encode("utf-8")).hexdigest()


def similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b).ratio()


def validate(text: str, lang: str, banned_words: list[str]) -> list[str]:
    problems = []
    low = text.casefold()
    for w in banned_words:
        if w and w.casefold() in low:
            problems.append(f"yasaklı kelime: {w}")
    for p in CLAIM_PATTERNS:
        if re.search(p, low):
            problems.append(f"doğrulanmamış iddia/sahte deneyim kalıbı: {p}")
    if not any(d in low for d in DISCLOSURE[lang]):
        problems.append("ekiple bağlantı belirtilmemiş")
    if not (150 <= len(text) <= 1500):
        problems.append(f"uzunluk uygun değil ({len(text)})")
    return problems


def template_text(audience: str | None, lang: str, seed: int, strategy: dict | None = None) -> tuple[str, str]:
    t = T[lang]
    aud = audience if audience in t["hook"] else "default"
    rnd = random.Random(seed)
    greet = rnd.choice(t["greet"].get(aud) or t["greet"]["default"])
    intro_i = rnd.randrange(len(t["intro"]))
    hooks = t["hook"][aud]
    hook_i = rnd.randrange(len(hooks))
    # learned preference: pick the better-performing hook more often, never outside the allowed set
    pref = (strategy or {}).get(f"hook:{lang}:{aud}")
    if pref is not None and 0 <= int(pref) < len(hooks) and rnd.random() < 0.6:
        hook_i = int(pref)
    picks = list(t["feature_pick"].get(aud, t["feature_pick"]["default"]))
    rnd.shuffle(picks)
    feats = [FACTS[lang][i] for i in picks[: rnd.choice([2, 3])]]
    body = " ".join(feats)
    ask = rnd.choice(t["ask"])
    text = f"{greet} {t['intro'][intro_i]}\n\n{hooks[hook_i]} {body}\n\n{ask}"
    return text, f"tpl:{lang}:{aud}:i{intro_i}:h{hook_i}"


def ollama_text(group: dict, lang: str, llm: dict, timeout: float = 120) -> str | None:
    facts = "\n".join(f"- {f}" for f in FACTS[lang])
    culture = (group.get("rules_text") or "")[:600]
    prompt = (
        ("Türkçe yaz. " if lang == "tr" else "Write in English. ")
        + f"Bir Telegram/Facebook grubuna doğal, samimi, reklam kokmayan kısa bir paylaşım yaz (en fazla 120 kelime). "
        f"Grup: {group.get('name')}. Hedef kitle: {group.get('audience')}. Grup kuralları/kültürü: {culture}\n"
        "Uygulama: Kıvılcım. SADECE şu bilgileri kullan, başka iddia, rakam, kullanıcı yorumu veya kişisel deneyim uydurma:\n"
        f"{facts}\n"
        "Uygulamayı bizim (küçük bir ekip) geliştirdiğimizi açıkça söyle. Link yazma. Hashtag kullanma. "
        "Sonunda dürüst geri bildirim iste. Sadece paylaşım metnini döndür."
    )
    try:
        r = httpx.post(f"{llm['ollama_url'].rstrip('/')}/api/generate",
                       json={"model": llm["model"], "prompt": prompt, "stream": False,
                             "options": {"temperature": 0.8}}, timeout=timeout)
        r.raise_for_status()
        return (r.json().get("response") or "").strip().strip('"')
    except Exception:
        return None


def ollama_available(llm: dict) -> bool:
    try:
        r = httpx.get(f"{llm['ollama_url'].rstrip('/')}/api/tags", timeout=3)
        names = [m.get("name", "") for m in r.json().get("models", [])]
        return any(n.split(":")[0] == llm["model"].split(":")[0] for n in names)
    except Exception:
        return False


def generate(group: dict, settings: dict, previous_texts: list[str], strategy: dict | None = None,
             seed_offset: int = 0, brain=None) -> dict:
    lang = group.get("language") if group.get("language") in ("tr", "en") else "tr"
    links = T[lang]["links"].format(**settings["links"])
    campaign = (settings.get("campaign_text") or {}).get(lang) or ""
    banned = settings.get("banned_words", [])
    llm = settings.get("llm", {})
    attempts = []

    def finish(body: str) -> str:
        parts = [body.strip()]
        if campaign:
            parts.append(campaign.strip())
        parts.append(links)
        return "\n\n".join(parts)

    if brain is not None and brain.uses("write"):
        problems: list[str] = []
        for _ in range(2):
            body = brain.write_post(group, lang, FACTS[lang], banned, previous_texts, strategy, problems or None)
            if not body:
                attempts.append("Yapay zekâ yanıt vermedi")
                break
            text = finish(body)
            problems = validate(text, lang, banned)
            if not problems and all(similarity(text, p) < 0.75 for p in previous_texts):
                return {"text": text, "template_key": "ai", "generator": "ai", "language": lang,
                        "notes": attempts}
            problems = problems or ["önceki bir metne çok benziyor"]
            attempts.append("; ".join(problems))

    if llm.get("provider") == "ollama":
        for _ in range(2):
            body = ollama_text(group, lang, llm)
            if not body:
                attempts.append("ollama yanıt vermedi")
                break
            text = finish(body)
            problems = validate(text, lang, banned)
            if not problems and all(similarity(text, p) < 0.75 for p in previous_texts):
                return {"text": text, "template_key": f"llm:{llm['model']}", "generator": f"ollama:{llm['model']}",
                        "language": lang, "notes": attempts}
            attempts.append("; ".join(problems) or "önceki bir metne çok benziyor")

    base_seed = int(hashlib.md5(f"{group.get('platform')}:{group.get('external_id')}".encode()).hexdigest(), 16) % 10**8
    for i in range(12):
        body, key = template_text(group.get("audience"), lang, base_seed + seed_offset + i * 7919, strategy)
        text = finish(body)
        problems = validate(text, lang, banned)
        if not problems and all(similarity(text, p) < 0.85 for p in previous_texts):
            return {"text": text, "template_key": key, "generator": "template", "language": lang, "notes": attempts}
        attempts.append("; ".join(problems) or "benzerlik yüksek")
    raise ValueError("Özgün ve kurallara uygun metin üretilemedi: " + " | ".join(attempts[-3:]))


def llm_classify(group: dict, llm: dict) -> dict | None:
    """Optional stricter second opinion from a local model (JSON)."""
    if llm.get("provider") != "ollama":
        return None
    prompt = ("Aşağıdaki çevrimiçi grubu değerlendir ve SADECE JSON döndür: "
              '{"category":"A|B|C","official_status":"gayriresmi|resmi|kurumsal|belirsiz","reason":"..."}. '
              "C: tanıtım yasak/ilgisiz/spam/ücretli. B: resmi kurum, okul, üniversite, belediye, şirket ya da emin değilsen. "
              "A: gayriresmi ve çocuk/öğretmen/veli/robotik/kodlama/elektronik ile ilgili.\n"
              f"Ad: {group.get('name')}\nAçıklama: {group.get('description')}\nKurallar: {(group.get('rules_text') or '')[:800]}")
    try:
        r = httpx.post(f"{llm['ollama_url'].rstrip('/')}/api/generate",
                       json={"model": llm["model"], "prompt": prompt, "stream": False, "format": "json"}, timeout=90)
        return json.loads(r.json().get("response") or "{}")
    except Exception:
        return None
