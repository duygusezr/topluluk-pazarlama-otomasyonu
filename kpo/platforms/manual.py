"""Platforms where automatic group posting is not permitted. Drafts go to the manual queue;
groups are added from the panel or imported from CSV."""
from __future__ import annotations

from .base import ManualPlatform


class Facebook(ManualPlatform):
    name = "facebook"
    manual_reason = ("Facebook, gruplara paylaşım için kullanılan Groups API'yi Nisan 2024'te kaldırdı; "
                     "kişisel hesapla tarayıcı otomasyonu kullanım koşullarına aykırı. Taslak manuel kuyruğa alınır.")


class LinkedIn(ManualPlatform):
    name = "linkedin"
    manual_reason = ("LinkedIn'in herkese açık API'si gruplara paylaşımı desteklemiyor; "
                     "otomasyon (scraping/bot) kullanıcı sözleşmesine aykırı. Taslak manuel kuyruğa alınır.")


class Discord(ManualPlatform):
    name = "discord"
    manual_reason = ("Discord'da kullanıcı hesabıyla otomasyon (self-bot) yasak; botlar ancak sunucu yöneticisi "
                     "eklerse yazabilir. Taslak manuel kuyruğa alınır.")


class Reddit(ManualPlatform):
    name = "reddit"
    manual_reason = ("Reddit API'si onaylı bir uygulama anahtarı ister ve çoğu subreddit kendi kendini tanıtmayı "
                     "sınırlar (10'da 1 kuralı). Taslak manuel kuyruğa alınır.")
