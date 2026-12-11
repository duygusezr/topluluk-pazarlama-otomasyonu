# Mimari

```
            ┌──────────────── Panel (static/index.html, build gerektirmez) ────────────────┐
            │  X-Admin-Token ile                                                            │
            ▼                                                                               │
   FastAPI (app.py) ── ayarlar/onaylar ──► SQLite (db.py, WAL) ◄── APScheduler (scheduler.py)
            │                                   ▲                    │ keşif 3s · analiz 2s ·
            │                                   │                    │ kuyruk 1s · etkileşim 6s · rapor 23:55
            ▼                                   │                    ▼
      pipeline.py: discovery → analyze (classifier.py) → content.py (+media.py) → publish_post
                                                                            │
                                                         guard.authorize ◄──┘  (tek kapı)
                                                                            │
                                                     platforms/telegram.py (Telethon) · manual.py
```

## Neden bu teknolojiler

- **Python + FastAPI**: tek dilde backend, zamanlayıcı ve testler. Bu bilgisayarda Python 3.11 kurulu.
- **SQLite (WAL)**: kurulum gerektirmez, tek dosya, yeniden başlatmada kayıp yok. PostgreSQL'e geçmek gerekirse yalnızca `db.py` değişir.
- **APScheduler**: aralıklar panelden değişince görevler yeniden kurulur; `coalesce` + `max_instances=1`.
- **Panel**: React/Next.js yerine tek HTML + düz JS. Node build zinciri, sürüm güncellemeleri ve ayrı sunucu gerektirmez; tüm işlevler (onay, düzenleme, zamanlama, ayarlar, acil durdurma) gerçek API'ye bağlı.
- **Ollama**: isteğe bağlı; kurulu değilse şablon üretici. Docker isteğe bağlı (bu bilgisayarda yok, Dockerfile Linux'a taşımak için).

## Güvenlik tasarımı

1. **Tek kapı**: Her paylaşım (zamanlayıcı, panel, test) `pipeline.publish_post` üzerinden geçer; o da aynı veritabanı işleminde gönderiyi ve grubu yeniden okuyup `guard.authorize` çağırır. Sıra: acil durdurma → platform durdurma/duraklatma → platform kapalı → kara liste / C → para (0 TL) → onay → platform yeteneği/üyelik/link izni → mükerrer → çalışma saatleri, günlük limit, aralık → metin kuralları.
2. **Onay, içerik özetine bağlı**: Onay `approvals` tablosunda `actor='panel'` ve gönderinin `content_hash`'i (metin + medya) ile kaydedilir. Metin ya da medya değişince özet değişir, onay geçersiz olur. Yalnızca `posts.approved_content_hash` alanını doldurmak yetmez (testte denendi).
3. **Mükerrer engeli**: `groups(platform, external_id)` UNIQUE; `posts(group_id) WHERE status='publishing'` kısmi UNIQUE indeks; gönderi `BEGIN IMMEDIATE` içinde `approved/scheduled → publishing` olarak tek seferde sahiplenilir. 6 iş parçacığıyla aynı anda deneme testinde tek gönderim çıkıyor.
4. **Görev kilidi**: `job_locks` tablosunda süreli kira; iki süreç ya da üst üste binen çalıştırma aynı görevi iki kez yapamaz.
5. **Yeniden başlatma**: `publishing` durumunda kalan gönderi tekrar denenmez, `failed` olarak işaretlenir (gönderilmiş olabilir).
6. **Sabit sınırlar** `settings.py` içinde kod sabiti; ayar doğrulayıcıları bunları aşan değerleri reddeder. Ayarları yalnızca panel/CLI/test yazabilir. Öğrenme (`pipeline.learn`) yalnızca `strategy` tablosuna şablon ve saat tercihi yazar.
7. **Sırlar**: `.env` ve `data/` git dışında; panel varsayılan olarak yalnızca `127.0.0.1`'de dinler.

## Veri modeli

- `groups`: platform, external_id, ad, link, üye, tür, açıklama, kurallar, kitle, dil, haftalık aktivite, resmî durum, tanıtım izni, ücretli tanıtım, üyelik, link/medya izni, ilgi, puan, kategori, `manual_category` (insan kararı), durum, gerekçe, kara liste, notlar, kaynak, tarihler.
- `posts`: grup, metin, `content_hash`, medya, dil, kitle, şablon anahtarı, üretici, durum (`pending_approval, approved, scheduled, manual_queue, publishing, published, dry_run, blocked, failed, rejected`), onay özeti/tarihi, zaman, yayın tarihi, platform mesaj id'si, link, hata, maliyet (0).
- `approvals` (panel işlemlerinin denetim kaydı), `engagement`, `settings`, `strategy`, `job_locks`, `job_runs`, `notifications`, `spend` (boş kalır), `platform_state`.

## Puanlama (0–100)

İlgi (anahtar kelime eşleşmesi, en çok 40) + kitle önceliği (veli/robotik/BT öğretmeni 20 ... yazılım 8) + büyüklük (log ölçek, en çok 15) + haftalık aktivite (en çok 15) + tanıtım izni (açık 10, bilinmiyor 4, yasak 0).

## Öğrenme

Etkileşim ölçümü (tepki×2 + yanıt×3) en az 2 örneği olan şablon kancaları ve saatler için ortalanır; en iyisi `strategy` tablosuna yazılır. Şablon üretici bu kancayı %60 olasılıkla seçer, saat planlayıcı çalışma saatleri içindeyse o saati kullanır. Kurallar, onay ve limitler öğrenmenin dışındadır.
