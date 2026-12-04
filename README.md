# Instagram Reels Remix & Repost

Kendi Reels'lerini her gün otomatik olarak alır, hafif değişikliklerle
(renk/kontrast varyasyonu, hafif keskinlik/vinyet, hız değişimi) yeniden
işler ve resmi **Meta Graph API** ile tekrar paylaşır. Kullanıcı adı/şifre ile giriş
yoktur — yalnızca Instagram Business hesabına bağlı bir erişim token'ı
kullanılır, bu yüzden hesap askıya alınma riski şifre-tabanlı bot
yöntemlerine göre çok daha düşüktür.

## Nasıl çalışır

1. GitHub Actions her gün belirlediğin saatte tetiklenir.
2. Script, Graph API üzerinden kendi hesabındaki videoları listeler.
3. Günlük paylaşım kuralına göre (aşağıya bak) bir video seçer, indirir.
4. `ffmpeg` ile renk/kontrast/keskinlik/vinyet oynatır + hafif hız değişimi
   uygular (yatay çevirme kasıtlı olarak kullanılmıyor — videonun içine
   gömülü yazıları ters/okunmaz hale getiriyordu).
5. İşlenmiş videoyu geçici olarak Supabase Storage'a yükler (Instagram'ın
   videoyu çekebilmesi için herkese açık bir URL gerekiyor).
6. Graph API ile Reels olarak yayınlar, sonra geçici dosyayı Supabase'ten
   siler.
7. Hangi orijinal videonun kaç kez remix'lendiğini `state/processed.json`
   içinde (Supabase Storage'ta) tutar, böylece aynı video art arda
   kullanılmaz.

## Günlük paylaşım kuralı

Günde **5-7 video** paylaşılır, hepsi 09:00-20:40 arasına rastgele dağıtılan
saatlerde (her gün farklı saatler; planlanan saatler arası en az 100 dakika,
gerçekte iki paylaşım arası en az ~80 dakika, çünkü yoklama 15 dakikada bir
yapılıyor):

- **1 tane "çok izlenen" video** — izlenmesi **300.000 ve üzeri** olan
  videolar arasından, **en çok izlenenden aza doğru** sırayla; her gün bir
  sonraki gelir. Bu videoların hepsi sırayla paylaşılınca tur başa döner ve
  yine en yüksekten başlar.
- **4-6 tane rastgele video** — yalnızca izlenmesi **300.000'in altında** olan
  videolar arasından rastgele seçilir. Aynı video, hepsi bir kez
  paylaşılmadan tekrar gelmez (onun da kendi turu vardır).
- Çok izlenen videonun günün hangi paylaşımı olacağı her gün rastgele
  belirlenir. Bir havuz boşsa (ör. hiç 300 bin üstü video yok) paylaşım
  diğer havuzdan yapılır, gün boş geçmez.
- Yoklamalar atlanırsa bile günün çok izleneni kaybolmaz: planlanan saati
  kaçacak gibi olursa, günün son paylaşımına bırakılmaz, bir önceki paylaşımda
  yapılır.
- Altyapı hatası (Supabase yükleme/ağ hatası, hepsinin birden indirilememesi)
  çok izlenen sırasını bozmaz: o video "denendi" sayılmaz, sonraki yoklamada
  aynı sıradan devam edilir. Yalnız o videoya özgü kalıcı hatalar (ffmpeg
  açamıyor, dosya çok büyük, tek başına indirilemiyor) videoyu o turda atlar.
- Bir yoklamada en çok 6 çok izlenen ve 12 rastgele aday indirilmeye çalışılır
  (kesintide iş çok uzamasın diye); bir video, başka videoların indirilebildiği
  3 ayrı yoklamada indirilemezse o turda atlanır. Hiçbir videonun inmediği tam
  kesintide hiçbir sayaç artmaz.
- Günlük sert tavan 7 paylaşımdır (`DAILY_PUBLISH_LIMIT`).

Ayarlar: `MEDIA_SELECTION=daily_top_plus_random` (iş akışının varsayılanı;
eski `top_viewed_cycle`, `random`, `most_liked` modları elle çalıştırmada
seçilebilir), eşik `TOP_MIN_VIEWS` (varsayılan `300000`). Eski moddan
geçişte, eski turda son günlerde paylaşılmış videolar yeni turda "kullanıldı"
sayılır, yani hemen tekrar gelmez.

## Kurulum

### 1. Instagram / Meta tarafı

1. Instagram hesabının **Business veya Creator** olduğunu ve bir
   **Facebook Sayfası'na bağlı** olduğunu doğrula (Instagram ayarları >
   Hesap türü ve araçlar).
2. [developers.facebook.com](https://developers.facebook.com/) üzerinden
   yeni bir uygulama oluştur (tür: **Business**).
3. Uygulamaya **Instagram Graph API** ürününü ekle.
4. Uygulama ayarlarından Facebook Sayfanı ve ona bağlı Instagram hesabını
   bağla.
5. **App roles > Roles** kısmından kendi Instagram/Facebook hesabını
   "Instagram Tester" olarak ekle ve Instagram uygulamasından gelen daveti
   kabul et (kendi hesabın için app review beklemeden çalışması için bu
   yeterli).
6. **Graph API Explorer**'da uygulamanı seçip şu izinlerle bir kullanıcı
   token'ı üret: `instagram_basic`, `instagram_content_publish`,
   `pages_show_list`, `pages_read_engagement`.
7. Bu kısa ömürlü token'ı, aynı Explorer'daki "Access Token Debugger" ile
   **uzun ömürlü (60 gün) token**'a çevir. Bu token'ı bir kez GitHub
   sırrına (`IG_ACCESS_TOKEN`) girmen yeter; sonrasını sistem kendisi yeniler
   (bkz. "Erişim anahtarı otomatik yenileme").
8. `IG_BUSINESS_ACCOUNT_ID`'ni bulmak için:
   `GET /me/accounts` → sayfanı bul → o sayfa için
   `GET /{page-id}?fields=instagram_business_account` → dönen ID budur.

### 2. Supabase tarafı

Mevcut Swapla Supabase projesini kullanmak yerine **ayrı, yeni bir
Supabase projesi** açmanı öneririm — bu tamamen farklı bir iş, aynı
projede karışmasın.

1. [supabase.com](https://supabase.com) üzerinde yeni proje oluştur.
2. **Storage** kısmından `insta-repost` adında **public** bir bucket aç.
3. **Project Settings > API** kısmından `URL` ve `service_role` key'ini al
   (service_role key'i asla client tarafında/mobil uygulamada kullanma —
   bu sadece bu otomasyon script'i için).

### 3. GitHub tarafı

1. Bu klasörü bir GitHub reposuna push et (istersen bu adımı benimle
   birlikte, onayınla yaparız).
2. Repo **Settings > Secrets and variables > Actions** kısmından şu
   secret'ları ekle:
   - `IG_BUSINESS_ACCOUNT_ID`
   - `IG_ACCESS_TOKEN`
   - `SUPABASE_URL`
   - `SUPABASE_SERVICE_ROLE_KEY`
3. İstersen `CAPTION_SUFFIX` adında bir **variable** ekle (ör. "Sipariş
   için DM 📩") — her paylaşımın altına otomatik eklenir.
4. `.github/workflows/repost.yml` içindeki `cron` satırını istediğin
   saate göre ayarla (saat UTC cinsinden).

### 4. Test — deneme modu

Push'tan sonra Actions sekmesinden workflow'u **"Run workflow"** ile elle
tetikleyebilirsin. Elle tetiklemede karşına çıkan **"Deneme modu"**
kutucuğu varsayılan olarak **işaretli** gelir: bu modda video işlenip
Supabase'e yüklenir ama Instagram'a paylaşılmaz. Çalıştırma bitince
run sayfasının en altındaki **Summary**'de video linkini görüp
izleyebilirsin. Beğendiysen "Run workflow"u tekrar açıp bu sefer
**Deneme modu kutucuğunu kapatarak** çalıştır — bu sefer gerçekten
Instagram'a paylaşılır.

Zamanlanmış (cron) çalıştırmalar her zaman gerçek paylaşım yapar, deneme
modunda çalışmaz — deneme modu yalnızca elle tetiklemede kullanılır.

## Erişim anahtarı: iki yol

Betik anahtarın önekine bakıp doğru Graph adresini kendisi seçer:

| Anahtar türü | Önek | Adres | Süre |
|---|---|---|---|
| **Sistem kullanıcısı anahtarı (SUAT) — önerilen** ("Unified Login", Expiration: Never) | `EAA...` | `graph.facebook.com` | Süresiz; yenileme gerekmez, sır doğrudan kullanılır (özel kovaya da yazılmaz). Logda "süresiz sistem kullanıcısı anahtarı, yenileme gerekmiyor" görünür. |
| Instagram Login anahtarı (eski yol) | `IGAA...` | `graph.instagram.com` | 60 gün; aşağıdaki otomatik yenileme devreye girer. |

Önerilen yol: Meta panelinde sistem kullanıcısı anahtarını (Expiration: Never)
üretip `IG_ACCESS_TOKEN` sırrına girmek. Aşağıdaki bölüm yalnız `IGAA...`
anahtarları için geçerlidir.

## Erişim anahtarı otomatik yenileme (yalnız `IGAA...` anahtarları)

Instagram Login anahtarları 60 gün geçerli ve süresiz türü yok; ama geçerli
(en az 24 saatlik) bir anahtar `refresh_access_token` ile her seferinde yeni
60 günlük anahtara çevrilebiliyor. Bu yüzden `repost` işi (kilit alındıktan
sonra, `scripts/repost.py` içindeki `ensure_fresh_token`) anahtarı **3 günde
bir** kendiliğinden yeniliyor; sistem günde birkaç kez çalıştığı için anahtar
pratikte hiç dolmuyor. `gate` işi Instagram'a gitmez, yenileme yapmaz.

- **Nerede tutuluyor:** GitHub sırları yazılamadığı için yenilenen anahtar
  Supabase Storage'da **özel** (`public: false`) `insta-repost-private`
  kovasında, `token/ig_token.json` dosyasında saklanır (kova yoksa betik
  service role ile özel olarak oluşturur). Kova herkese açık görünürse
  anahtar oraya **yazılmaz** ve yenileme yapılmaz (uyarı basılır). Video
  kovası (`insta-repost`) herkese açıktır; anahtar oraya asla yazılmaz.
- **Hangi anahtar kullanılır:** dosyadaki kayıt, kaydedildiği andaki GitHub
  sırrının parmak iziyle (sha256 ilk 16 hane) birlikte durur. Parmak izi
  şimdiki sırla aynıysa saklanan (yenilenmiş) anahtar kullanılır; farklıysa
  (sırra yeni anahtar girdin) sırdaki anahtar devreye girer ve kayıt sıfırlanır.
- **Yenileme başarısız olursa** çalıştırma düşmez, eldeki anahtarla devam
  edilir. Anahtarın bitmesine 10 günden az kalmışsa Actions çıktısında
  `::warning::Instagram anahtarı X gün içinde dolacak, yenilenemedi` görünür.
- **Loglar:** repo herkese açıksa çalıştırma kayıtları da herkese açıktır;
  bu yüzden diskten/API'den gelen her anahtar `::add-mask::` ile maskelenir ve
  log/hata metinlerindeki `access_token=...` değerleri `***` yapılır.
- **Sırrı ne zaman elle güncellemelisin:** yalnızca anahtar gerçekten ölürse
  (sistem 60 gün hiç çalışmazsa ya da anahtar iptal edilirse). Yeni anahtarı
  `IG_ACCESS_TOKEN` sırrına gir; ilk çalıştırmada otomatik devralınır.
- Geliştirme testleri: `pip install -r requirements-dev.txt && python -m pytest -q tests/`
  (gerçek ağ çağrısı yok).

## Ayarlanabilir şeyler

- `MAX_REPOSTS_PER_VIDEO`: aynı videonun en fazla kaç kez remix'lenip
  paylaşılacağı (varsayılan 1).
- `scripts/repost.py` içindeki `process_video`: renk/kontrast/saturasyon
  aralıkları, keskinlik/vinyet yoğunluğu, kırpma oranı — hepsi orada.

## Kilit ve Supabase önbelleği (IR-4)

Kilit (`state/lock.json`), durum (`state/processed.json`) ve anahtar dosyası
Supabase Storage'da duruyor; Storage nesneleri CDN'den sunulduğu için yazılıp
hemen okunan dosyalar eski içerikle okunabiliyordu (kilit "bizim değil"
görünüp paylaşımlar duruyordu). Artık bu dosyaların tüm okumaları her istekte
benzersiz `cacheNonce` sorgu parametresi + `Cache-Control: no-cache` ile
yapılıyor, yazmalar `Cache-Control: no-cache, max-age=0` ile yükleniyor.

Bakım: Actions → "Run workflow" → `lock_selftest` = açık. Paylaşım yapmaz,
yalnız `state/lock-selftest.json` üzerinde önbelleksiz/önbellekli okumayı
karşılaştırıp log'a yazar (satırlar `[lock_selftest]` ile başlar).

## Riskler / bilinmesi gerekenler

- Instagram günlük paylaşım sayısına limit koyuyor (hesaba göre
  genelde 25-50 arası) — günde 5-7 paylaşımla bu sorun olmaz.
- Uzun ömürlü token'lar ~60 günde sona eriyor; ama sistem token'ı kendisi
  yeniliyor (aşağıya bak). Yalnızca sistem 60 gün hiç çalışmazsa token
  ölür ve sırrı elle yenilemen gerekir.
- Aynı içeriği ufak değişikliklerle geri paylaşmak Instagram'ın "recycled
  content" tespiti nedeniyle bazı videolarda daha düşük dağıtım
  görebilir — bu senin zaten manuel yaptığın ve işe yaradığını söylediğin
  bir strateji, script sadece elle yaptığını otomatikleştiriyor.
- Graph API bazı (özellikle çok yüksek performanslı) videolar için
  `media_url` hiç vermiyor — script bu durumda videonun herkese açık
  sayfasını (permalink) okuyup dosya linkini kendisi bulmaya çalışır. Bu
  yedek yöntem Instagram'ın sayfa yapısına bağlı olduğundan, Instagram
  bunu değiştirirse zaman zaman bozulup tamir gerektirebilir — resmi API
  gibi garantili değildir.
