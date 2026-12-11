# Topluluk Pazarlama Otomasyonu

Bir ürünü, uygulamayı ya da kampanyayı doğru çevrim içi topluluklara ulaştırmak için geliştirilmiş, yapay zekâ destekli bir pazarlama otomasyon platformu.

Platform tanıtılacak ürünü ve hedef kitleyi tanır. Bunlara uygun toplulukları kendisi bulur ve analiz eder, her topluluğa özel içerik üretir, yayınları planlı ve kontrollü biçimde yapar ve sonuçları raporlar. Tanıtılacak şey bir mobil uygulama, bir web sitesi, bir etkinlik ya da bir hizmet olabilir; kampanya ayarları değiştirilerek aynı altyapı farklı ürünler için kullanılabilir.

## Öne çıkanlar

- **Akıllı topluluk keşfi:** Facebook grupları ve Telegram toplulukları gibi platformlarda, kampanyanın anahtar kelimelerine göre Türkçe ve yabancı dilde yeni topluluklar düzenli olarak taranır.
- **Topluluk analizi ve puanlama:** Her topluluk konusu, kitlesi, dili, büyüklüğü ve kurallarına göre değerlendirilir ve öncelik sınıfına (A / B / C) ayrılır.
- **Kitleye özel içerik:** Her topluluk için hedef kitleye uygun metin, görsel ya da video ve bağlantılar hazırlanır. Tekrarlayan içerik otomatik olarak engellenir.
- **Kontrollü yayın akışı:** İçerikler yayından önce yönetim panelinde gözden geçirilir. Yayın, platform kurallarına, zaman aralıklarına ve günlük/haftalık kotalara uygun şekilde sıraya alınır.
- **Tarayıcı ajanı:** Paylaşım API'si sunmayan platformlarda yapay zekâ ajanı, yetkili hesabın tarayıcı oturumunda çalışır. Topluluk kurallarını okur, gerekirse topluluğa katılır, yayını yapar ve yayının gerçekten göründüğünü doğrular.
- **Canlı izleme ve raporlama:** Panelde ajanın o anda ne yaptığı, sıradaki yayınların tahmini saatleri ve yapılan yayınlar bağlantılarıyla görünür. Her gün otomatik bir özet rapor üretilir.
- **Hesap güvenliği:** Topluluk kuralları ve platform uyarıları dikkate alınır. Spam sayılabilecek davranışlar sınırlandırılır. Bir platformdan güvenlik uyarısı gelirse o platformdaki otomasyon kendiliğinden durur.

## İş akışı

```
Kampanya ayarları ─► Keşif ─► Analiz ─► İçerik üretimi ─► İnceleme ─► Yayın kuyruğu ─► İzleme ve rapor
```

| Aşama | Ne yapılır | Sıklık |
|---|---|---|
| Keşif | Anahtar kelimelerle yeni topluluk arama | 3 saatte bir |
| Analiz | Uygunluk puanı ve öncelik sınıfı | Keşiften sonra |
| İçerik üretimi | Topluluğa özel metin ve medya | Analizden sonra |
| İnceleme | Panelde içeriği onaylama, düzenleme ya da reddetme | Kullanıcı |
| Yayın | Kotalara ve zaman aralıklarına uyarak paylaşım | Çalışma saatlerinde, saatte bir |
| İzleme | Yayın bağlantıları, sonuçlar, günlük rapor | Sürekli ve her gece |

## Kampanya ayarları

Tanıtılacak ürün yönetim panelinden ve yapılandırma dosyalarından tanımlanır:

- **Anahtar kelimeler:** Dil bazında, keşifte aranacak konular.
- **Hedef kitle:** Diller ve topluluk tercihleri.
- **İçerik:** Metin şablonları, bağlantılar, görsel ve video klasörleri, yasaklı kelimeler.
- **Yayın düzeni:** Çalışma saatleri, platform bazında günlük ve haftalık kotalar, iki yayın arasındaki süre, topluluklara katılım sınırı.
- **Hesaplar:** Her platformda yayını yapacak hesap.

## Kurulum

Gereksinimler: Python 3.11+, Google Chrome. Tarayıcı ajanı için yapay zekâ komut satırı aracı ve Chrome eklentisi gerekir.

```powershell
# Windows
start.bat
```

```sh
# Linux / macOS
sh start.sh
```

- **İlk çalıştırma:** Sanal ortam kurulur ve bağımlılıklar yüklenir.
- **Yönetim paneli:** <http://127.0.0.1:8765/>. Yalnızca yerel makineden erişilir; yönetici anahtarı `data/admin_token.txt` dosyasındadır.
- **Otomatik başlatma:** `autostart.bat` ile sistem bilgisayar açılınca kendiliğinden başlatılabilir.
- **Deneme modu:** Platform ilk açılışta deneme modundadır; canlı yayın panelden açılır.
- **Yapılandırma örneği:** `.env.example`.

## Yönetim paneli

| Bölüm | İçerik |
|---|---|
| Genel bakış | Canlı akış, zamanlanmış görevler, ajan durumu |
| Onay merkezi | İncelemeyi bekleyen içerikler, platforma göre filtreleme |
| Onayladıklarım | Yayın sırası, tahmini yayın saatleri, sonuçlar |
| Paylaştıklarım | Yapılan yayınlar ve bağlantıları |
| Manuel kuyruk | Otomatik yayınlanamayan içerikler |
| Gruplar | Bulunan topluluklar, sınıflar, kara liste |
| Raporlar | Günlük raporlar |
| Ayarlar | Kampanya, kotalar, platformlar ve hesaplar |

## Mimari

```
kpo/
  app.py              Yönetim paneli ve API (FastAPI)
  pipeline.py         Keşif, analiz, içerik, yayın kuyruğu, izleme, rapor
  guard.py            Yayın öncesi tüm kontrollerin tek noktası
  scheduler.py        Zamanlanmış görevler (APScheduler)
  settings.py         Ayarlar ve değiştirilemez üst sınırlar
  ai_agent.py         İçerik üretimi, keşif ve analizde yapay zekâ
  agent_cli.py        Tarayıcı ajanının çalıştırdığı komut satırı aracı
  platforms/          Telegram, tarayıcı ajanı ve manuel platformlar
  static/index.html   Panel arayüzü
tests/                Otomatik testler (pytest)
KULLANIM.md           Ayrıntılı kullanım rehberi
MIMARI.md             Mimari notları
```

Teknolojiler: Python, FastAPI, SQLite, APScheduler, Telethon.

## Testler

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests
```

Testler gerçek platformlara bağlanmaz; ajan ve platformlar için sahte çalıştırıcılar kullanılır.

## Lisans

Özel proje. Tüm hakları saklıdır.
