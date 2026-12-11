# Kıvılcım Pazarlama Otomasyonu: Kullanım Rehberi

Topluluk bulan, grupları analiz edip A/B/C diye ayıran, her gruba özel metin hazırlayan, onayınızla (ya da kurallar izin veriyorsa otomatik olarak) paylaşan ve sonuçları takip eden yerel bir sistemdir. Harcama limiti kodda **0 TL** olarak sabittir.

## 1. Başlatma (tek komut)

Uygulama kendi klasöründe durur: `C:\Users\sezer\Desktop\kivilcim-pazarlama-otomasyonu` (robotik uygulama projesinden bağımsız).

Windows: `start.bat` dosyasına çift tıklayın, ya da:

```powershell
powershell -ExecutionPolicy Bypass -File start.ps1
```

Linux/macOS: `sh start.sh`

İlk çalıştırmada sanal ortam kurulur ve paketler (hepsi ücretsiz, açık kaynak) indirilir. Ardından:

- Panel: <http://127.0.0.1:8765/>
- Yönetici anahtarı: `data/admin_token.txt`

Pencere açık kaldığı sürece zamanlayıcı çalışır; yapay zekâ oturumuna ihtiyaç yoktur. Bilgisayar açılınca kendiliğinden başlasın isterseniz Görev Zamanlayıcı'ya "oturum açıldığında `start.bat` çalıştır" görevi ekleyin.

## 2. İlk kurulum adımları

1. Paneli açın, anahtarla giriş yapın.
2. **Gruplar › topluluklar.csv içe aktar**: `import/topluluklar.csv` (ya da `.env` içindeki `KPO_IMPORT_CSV`) içeri alınır ve analiz edilir. CSV'de B/C olarak işaretlenenler korunur.
   Tanıtım görsel/videoları `.env` içindeki `KPO_MEDIA_DIRS` klasörlerinden seçilir (boşsa `media/`).
3. **Ayarlar**: çalışma saatleri, günlük limit, dil, hedef kitle, yasaklı kelimeleri kontrol edin.
4. Sistem **deneme modunda (dry run)** başlar: hiçbir şey gönderilmez, her şey kaydedilir. Gerçek paylaşıma hazır olduğunuzda Ayarlar'dan kapatın.

## 3. Telegram bağlantısı (isteğe bağlı, ücretsiz)

Keşif, otomatik paylaşım ve etkileşim takibi yalnızca Telegram'da tam otomatik çalışır (resmî API).

1. <https://my.telegram.org> › *API development tools* › bir uygulama oluşturun, `api_id` ve `api_hash` alın.
2. `.env` dosyasına yazın: `TG_API_ID=...`, `TG_API_HASH=...`
3. Bir kez giriş yapın (Telegram'ın gönderdiği kodu siz yazarsınız):
   ```powershell
   .\.venv\Scripts\python.exe -m kpo.telegram_login
   ```
4. Sistemi yeniden başlatın. Panelde Telegram "hazır" görünür.

Sistem **gruplara kendisi katılmaz ve captcha çözmez.** Katılma ve doğrulamayı siz yaparsınız; hesap grupta değilse gönderi manuel kuyruğa düşer.

## 4. Günlük kullanım

| Sekme | Ne işe yarar |
|---|---|
| Genel bakış | Sayılar, platform durumu, zamanlanmış görevler, "Şimdi çalıştır" düğmeleri |
| Onay merkezi | B gruplarının metinleri: **Onayla ve paylaş, Metni düzenle, Görseli değiştir, Yeniden oluştur, İleri tarihe zamanla, Reddet, Kara listeye al** |
| Manuel kuyruk | Facebook/LinkedIn/Discord/Reddit ve katılmadığınız gruplar: metni kopyalayın, grubu açın, kendiniz paylaşın, "Elle paylaştım" deyin |
| Gruplar | Tüm gruplar, puan, kategori, gerekçe; elle kategori verme, grup ekleme, kara liste |
| Takvim | Geçmiş ve planlanmış paylaşımlar |
| Analitik | Ölçülen görüntülenme/tepki/yanıt; öğrenilen şablon ve saat tercihleri |
| Raporlar | Her gün saat 23:55'te oluşan günlük rapor (`data/reports/` içine de yazılır) |
| Bildirimler | Güvenlik uyarıları, hatalar, onay istekleri |
| Ayarlar | Tüm ayarlar; sağ üstte **ACİL DURDUR** |

Telefona bildirim isterseniz Ayarlar'a bir ntfy.sh konu adı yazın ve telefondaki ücretsiz ntfy uygulamasında aynı konuya abone olun.

## 5. Kategoriler ve kurallar

- **A**: gayriresmî, ilgili, tanıtımı yasaklamayan grup. Otomatik paylaşım ancak *Ayarlar › Otomatik paylaşım* **ve** platformun otomatik paylaşım kutusu açıksa ve puan eşiğin üstündeyse yapılır.
- **B**: resmî/kurumsal ya da emin olunamayan grup (okul, MEB, TÜBİTAK, üniversite, belediye, dernek...). **Her zaman** panelden açık onay ister. Sessiz kalmak onay değildir. Onaydan sonra metin ya da görsel değişirse onay düşer.
- **C**: kanal/yazma izni yok, tanıtım yasak, ücretli tanıtım, ilgisiz, ölü ya da kara listede. Hiç paylaşılmaz.

Kodda sabit, panelden de değiştirilemeyen kurallar: bütçe 0 TL; B için açık onay; günde en fazla 10 paylaşım; bir keşif turunda en fazla 6 arama; aynı gruba bekleme süresi en az 7 gün; daha önce paylaşılan bir metnin neredeyse aynısı gönderilmez; yapay zekâ ayarları değiştiremez.

## 6. Güvenlik davranışları

- Telegram "yavaşla" (FloodWait) derse platform o süre + 1 dk duraklatılır.
- Spam/ban uyarısı (PeerFlood vb.) gelirse platform **durdurulur**, panelde kırmızı uyarı çıkar; siz kontrol edip "Yeniden başlat" deyene kadar kapalı kalır.
- Program paylaşım sırasında kapanırsa o gönderi tekrar denenmez, "başarısız: platformda kontrol edin" diye işaretlenir (çift gönderi riski yok).

## 7. Yapay zekâ

- Varsayılan: **şablon üretici** (kurulum gerekmez). Kitleye göre değişen selamlama, giriş, kanca ve yalnızca mağaza metinlerinde yazan özelliklerle her gruba farklı metin kurar.
- İsteğe bağlı: **Ollama** (ücretsiz, yerel). <https://ollama.com> kurun, `ollama pull qwen2.5:7b` çalıştırın, Ayarlar › Yapay zekâ › Ollama seçin. Model çıktısı uydurma iddia, sahte deneyim, yasaklı kelime ya da ekiple bağlantıyı gizleme içerirse reddedilir ve şablona dönülür. Sınıflandırmada model yalnızca kararı **sıkılaştırabilir**.
- Bu bilgisayarda şu an Ollama kurulu değil; sistem şablon üreticiyle çalışıyor.

## 8. API'si olmayan platformlar: Ajan + Chrome ile paylaşım

Facebook, LinkedIn, Discord ve Reddit için isteğe bağlı bir seçenek var. Bu seçenek açıkken, **panelden onayladığınız** her paylaşımı Ajan sizin Chrome'unuzda, sizin hesabınızla yapar.

**Nasıl çalışır**
1. Bu platformlardaki her gönderi, A grubu bile olsa, **tek tek onay** ister. Onay vermediğiniz hiçbir şey paylaşılmaz.
2. Onayladığınızda sistem arka planda yapay zekâ komut satırı aracını Chrome ile çalıştırır. Ajan:
   - Topluluğu yeni bir sekmede açar.
   - Paylaşacağı hesabın adını kontrol eder.
   - Metni **aynen** yapıştırır ve bir kez paylaşır.
   - Bağlantıyı geri bildirir ve sekmeyi kapatır.
3. Sonuç birkaç dakika içinde panelde görünür.

**Kurallar**
- Gruba katılmaz, üyelik sorularını cevaplamaz, captcha veya doğrulama yapmaz. Bu durumlarda gönderi manuel kuyruğa düşer.
- Captcha, "çok hızlı paylaşıyorsunuz", spam ya da kısıtlama uyarısı görürse o platformu **durdurur**. Panelde kırmızı uyarı çıkar.
- Topluluk kuralları tanıtımı yasaklıyorsa paylaşmaz; gönderi manuel kuyruğa düşer.
- Reddit'te ilk satırı başlık yapar ve görsel eklemez.
- Zaman aşımı olursa tekrar denemez. Gönderi "başarısız: elle kontrol edin" olarak işaretlenir, böylece aynı şey iki kez paylaşılmaz.
- Deneme modunda Ajan hiç çalıştırılmaz.

**Maliyet:** Yapay zekâ aracının giriş yaptığı aboneliğinizi kullanır. Ücretli API anahtarı tanımlıysa ücretli API'ye düşeceği için sistem çalıştırmayı reddeder (0 TL kuralı). Abonelik kullanım limiti dolarsa platform 1 saat duraklatılır, ücretli kullanıma geçilmez.

**Açmak için**
1. Chrome açık olmalı, yapay zekâ Chrome eklentisi bağlı olmalı ve ilgili sitede oturumunuz açık olmalı.
   - Eklenti ilk seferde site izni isteyebilir; izni siz verin.
2. Panel › Ayarlar › Platformlar bölümünde:
   - Platformu **açık** yapın.
   - **Ajan + Chrome ile paylaş** kutusunu işaretleyin.
   - "Paylaşan hesap adı" alanına o platformda görünen adınızı yazın. Böylece Ajan yanlış sayfa ya da profil adına paylaşmaz.
3. Onay merkezinde **Onayla ve paylaş** düğmesine, manuel kuyrukta **Ajan ile paylaş** düğmesine basın.

**Risk:** Bu platformların kullanım koşulları kişisel hesapla otomasyonu kısıtlayabilir. Discord bunu açıkça yasaklıyor. Her paylaşım sizin onayınızla ve tek tek yapılsa da hesap kısıtlanma riski vardır. Günlük limit ve iki paylaşım arası süre düşük tutulmalı.

## 8b. Yapay zekâ: bilgisayardaki yapay zekâ aracı

Sistem, bilgisayarınızda kurulu yapay zekâ komut satırı aracını kullanır. Bu, yapay zekâ hesabınızın aboneliğiyle çalışır; API anahtarı gerekmez.

**Açmak için:** Panel › Ayarlar › **Yapay zekâ ajanı** bölümünü açın. Hangi işleri yapacağını kutulardan seçin:
- **Metin yazsın:** Her gruba özel, grubun diline ve kurallarına uygun, öncekilerden farklı bir metin yazar. Linkleri kod ekler. Yasaklı kelime, iddia ya da tekrar varsa metin reddedilir ve şablon kullanılır.
- **Grupları analiz etsin:** İkinci görüş verir ama yalnızca kararı **sıkılaştırabilir**. C grubunu A yapamaz.
- **Video/görsel seçsin:** Platforma uygun medya türü listesinden en uygununu seçer. "Metni değiştir" düğmesi hem metni hem medyayı yeniler.
- **Yeni topluluk bulsun:** Facebook, LinkedIn, Reddit ve Discord'da Chrome'da arama yapar ve sonuçları **sadece okur**. Katılmaz, mesaj atmaz. Bulunan gruplar yine analizden ve sizin onayınızdan geçer.
- **Günlük analiz yazsın:** Günlük rapora yalnızca ölçülen sayılara dayalı bir yorum ve yarın için öneriler ekler. Öneriler otomatik uygulanmaz.

**Sınırlar:**
- Ajan paylaşım yapmaz, onay vermez, ayar değiştiremez. Metin işlerinde hiçbir aracı yoktur.
- Günlük çağrı sınırı varsayılan olarak 30'dur; kodda tavan 100'dür.
- Abonelik limiti dolarsa Ajan 1 saat duraklatılır.
- Ücretli API anahtarı tanımlıysa Ajan çalışmaz.
- Herhangi bir hatada sistem şablon ve anahtar kelime kurallarıyla çalışmaya devam eder.

**Medya türü (Ayarlar › Paylaşımda medya türü):**
- Telegram ve Facebook: dikey video (Reels 9:16).
- LinkedIn ve Discord: yatay video (16:9).
- Reddit: medya yok.
- Video platform sınırını aşarsa diğer yöndeki videoya, o da olmazsa görsele düşer. Örneğin Discord'da sınır 10 MB'tır.

## 9. Ne yapamaz (bilerek)

| Platform | Durum | Neden |
|---|---|---|
| Telegram | Keşif + paylaşım + etkileşim otomatik | Resmî MTProto API, kendi hesabınız |
| Facebook | Manuel kuyruk ya da onaylı Ajan + Chrome | Gruplara paylaşım API'si 2024'te kaldırıldı; tarayıcı otomasyonu kullanım koşullarına aykırı |
| LinkedIn | Manuel kuyruk ya da onaylı Ajan + Chrome | Herkese açık API grup paylaşımını desteklemiyor |
| Discord | Manuel kuyruk ya da onaylı Ajan + Chrome | Kullanıcı hesabıyla otomasyon (self-bot) yasak |
| Reddit | Manuel kuyruk ya da onaylı Ajan + Chrome | API anahtarı ve subreddit kuralları (kendini tanıtma sınırı) |

Uygulama indirme sayıları bu sistemden ölçülemez (Play Console / App Store Connect'te görünür); panel yalnızca platformun verdiği sayıları gösterir.

## 10. Testler

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests
```

40 test, gerçek bir platforma bağlanmadan (sahte Telegram ile) şunları doğrular: keşif ve mükerrer grup engeli, sınıflandırma, metin üretimi ve iddia denetimi, resmî grupta onay zorunluluğu (zamanlayıcı ve doğrudan çağrı dahil), onaydan sonra düzenlemenin onayı düşürmesi, mükerrer/eşzamanlı paylaşım engeli, zamanlanmış görevler ve kilit, yeniden başlatmada veri koruma, kayıtlar, 0 TL, acil durdurma ve güvenlik uyarısında platformun durması, panel ve yetkisiz istek engeli, günlük limit ve çalışma saatleri, etkileşim ve öğrenme.

## 11. Dosyalar

- `data/kpo.db`: SQLite veritabanı (tüm gruplar, gönderiler, onaylar, ayarlar). Yedeklemek için kopyalamanız yeterli.
- `data/logs/kpo.log`: hata kayıtları.
- `data/reports/`: günlük raporlar.
- `.env`: Telegram anahtarları (git'e girmez).
