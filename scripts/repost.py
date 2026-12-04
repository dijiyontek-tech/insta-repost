#!/usr/bin/env python3
"""
Kendi Instagram videolarini otomatik "remix"leyip (renk/kontrast/hız
varyasyonu) yeniden Reels olarak paylaşan script.

Paylaşım tamamen resmi Meta Graph API ile yapılır — kullanıcı adı/şifre ile
giriş yoktur. Kaynak videoyu indirmek için önce Graph API'nin verdiği
media_url kullanılır; API bazı (özellikle çok yüksek performanslı) videolar
için bu linki hiç vermiyor, o durumda videonun herkese açık sayfasından
(permalink) dosya linkini bulan bir yedek yönteme düşülür.
"""
import hashlib
import json
import math
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import requests

GRAPH_API_VERSION = "v27.0"
# "Instagram API with Instagram Login" akışıyla üretilen token'lar
# graph.facebook.com değil, graph.instagram.com üzerinden çalışıyor.
GRAPH_BASE = f"https://graph.instagram.com/{GRAPH_API_VERSION}"
# "Unified Login" ile üretilen sistem kullanıcısı anahtarları (SUAT, süresiz) "EAA"
# ile başlar ve graph.facebook.com üzerinde çalışır.
GRAPH_BASE_FACEBOOK = f"https://graph.facebook.com/{GRAPH_API_VERSION}"
SYSTEM_USER_TOKEN_PREFIX = "EAA"

IG_USER_ID = os.environ["IG_BUSINESS_ACCOUNT_ID"]
# GitHub sırrındaki anahtar. Tüm Graph API çağrıları bunu DOĞRUDAN değil,
# get_access_token() üzerinden kullanır: oradan dönen değer, ensure_fresh_token()
# çalıştıktan sonra Supabase'teki (özel kovada) yenilenmiş anahtar olabilir.
IG_SECRET_TOKEN = os.environ["IG_ACCESS_TOKEN"]
_active_token: Optional[str] = None

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_SERVICE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
SUPABASE_BUCKET = os.environ.get("SUPABASE_BUCKET", "insta-repost")
# Yenilenen Instagram anahtarı ASLA yukarıdaki kovaya yazılmaz (o kova herkese
# açık: videolar public URL ile sunuluyor). Ayrı, ÖZEL (public: false) kova.
SUPABASE_PRIVATE_BUCKET = os.environ.get("SUPABASE_PRIVATE_BUCKET", "insta-repost-private")
TOKEN_PATH = "token/ig_token.json"
TOKEN_REFRESH_AFTER = timedelta(days=3)
TOKEN_WARN_BEFORE = timedelta(days=10)
TOKEN_DEFAULT_LIFETIME_SECONDS = 60 * 24 * 3600
IG_REFRESH_URL = "https://graph.instagram.com/refresh_access_token"

STATE_PATH = "state/processed.json"
LOCK_PATH = "state/lock.json"
LOCK_STALE_SECONDS = 600
MAX_REPOSTS_PER_VIDEO = int(os.environ.get("MAX_REPOSTS_PER_VIDEO", "1"))
CAPTION_SUFFIX = os.environ.get("CAPTION_SUFFIX", "")
DRY_RUN = os.environ.get("DRY_RUN", "false").strip().lower() in ("1", "true", "yes")
# "random", "most_liked", "top_viewed_cycle" (izlenmesi en yüksekten en düşüğe
# doğru; bir tur tüketilince baştan başlar) ya da "daily_top_plus_random"
# (güncel kural: her gün 1 çok izlenen + 4-6 rastgele 300 bin altı video).
# top_viewed_cycle'da alt sınır uygulanmıyor — tüm videolar dahil.
MEDIA_SELECTION = os.environ.get("MEDIA_SELECTION", "random").strip().lower()
MIN_VIEW_COUNT = int(os.environ.get("MIN_VIEW_COUNT", "0"))
DAILY_TOP_MODE = "daily_top_plus_random"
# daily_top_plus_random: bu izlenme ve üzeri "çok izlenen" sayılır (günde 1 tane,
# en yüksekten aza doğru turla); bunun altındakiler rastgele havuzunu oluşturur.
TOP_MIN_VIEWS = int(os.environ.get("TOP_MIN_VIEWS", "300000"))
# Günün normal (rastgele) paylaşımlarına EK olarak her gün paylaşılan çok izlenen
# video sayısı.
DAILY_TOP_COUNT = 1
TRIAL_REEL = os.environ.get("TRIAL_REEL", "false").strip().lower() in ("1", "true", "yes")
# Günlük sert tavan — bu sayıya ulaşınca kalan çalıştırmalar indirme/işleme
# yapmadan sessizce atlanır (elle tetiklemeler dahil).
DAILY_PUBLISH_LIMIT = int(os.environ.get("DAILY_PUBLISH_LIMIT", "7"))


_known_secrets: set = set()
_TOKEN_QUERY_RE = re.compile(r"(access_token=)[^&\s\"'<>]+")
_TOKEN_JSON_RE = re.compile(r'("access_token"\s*:\s*")[^"]+')


def redact_secrets(text: str) -> str:
    """Log/hata metinlerinde anahtar değerlerini ***'a çevirir: URL'deki
    `access_token=...`, JSON'daki `"access_token": "..."` ve mask() ile
    kaydedilmiş tüm anahtarların kendisi. (Repo herkese açık; GitHub yalnız
    sırrın kendi değerini maskeliyor, yenilenmiş anahtarı değil.)"""
    text = _TOKEN_QUERY_RE.sub(r"\1***", str(text))
    text = _TOKEN_JSON_RE.sub(r"\1***", text)
    for secret in _known_secrets:
        text = text.replace(secret, "***")
    return text


def mask(token: str) -> None:
    """Anahtarı GitHub Actions loglarında maskeler (::add-mask::) ve kendi
    süzgecimize kaydeder. Anahtar kullanılmadan ÖNCE çağrılır."""
    if token:
        _known_secrets.add(token)
        print(f"::add-mask::{token}", flush=True)


def get_access_token() -> str:
    """Tüm Graph API çağrılarının kullandığı TEK anahtar kaynağı."""
    return _active_token if _active_token else IG_SECRET_TOKEN


def is_system_user_token(token: str) -> bool:
    return str(token).startswith(SYSTEM_USER_TOKEN_PREFIX)


def get_graph_base() -> str:
    """Kullanılan anahtarın önekine göre Graph taban adresi: `EAA...` (sistem
    kullanıcısı) → graph.facebook.com; diğerleri (IGAA... Instagram Login)
    → graph.instagram.com. Anahtar yenilendikten sonra da doğru kalır, çünkü
    her çağrıda aktif anahtara bakılır."""
    return GRAPH_BASE_FACEBOOK if is_system_user_token(get_access_token()) else GRAPH_BASE


def log(msg: str) -> None:
    print(f"[repost] {redact_secrets(msg)}", flush=True)


def raise_for_status_verbose(r: requests.Response) -> None:
    """r.raise_for_status() gibi ama hata gövdesini de loga yazar (Graph API/Supabase
    hata mesajları genelde JSON body içinde, aksi halde sebep görünmüyor).
    Hata mesajındaki URL `access_token=...` içerebilir; süzülerek yeniden fırlatılır."""
    if not r.ok:
        log(f"HTTP {r.status_code} yanıt gövdesi: {redact_secrets(r.text)[:2000]}")
    try:
        r.raise_for_status()
    except requests.HTTPError as exc:
        raise requests.HTTPError(redact_secrets(str(exc)), response=r) from None


# ---------- Supabase Storage yardımcıları ----------

def supabase_headers() -> dict:
    return {
        "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
        "apikey": SUPABASE_SERVICE_KEY,
    }


# Supabase Storage nesneleri CDN'den sunuluyor (varsayılan tarayıcı/CDN ömrü
# ~1 saat) ve bir nesne yazılınca/silinince CDN'deki eski kopyanın geçersiz
# kılınması "60 saniyeye kadar" sürebiliyor (Supabase Smart CDN belgesi). Kilit
# ve durum dosyası sık sık yazılıp hemen okunduğu için BU OKUMALAR eski içerik
# görebiliyordu (IR-4). Belgenin önerdiği yol: her isteğe benzersiz bir sorgu
# parametresi (cacheNonce) koymak — CDN her isteği ayrı bir anahtar sayıp
# kaynağa gider. İstek başlıkları (no-cache) ek önlem; yazmalarda da nesnenin
# kendi Cache-Control değeri 0'lanır.
CACHE_NONCE_PARAM = "cacheNonce"
NO_CACHE_REQUEST_HEADERS = {"Cache-Control": "no-cache", "Pragma": "no-cache"}
NO_CACHE_WRITE_VALUE = "no-cache, max-age=0"


def supabase_write_headers(content_type: str = "application/json", **extra: str) -> dict:
    """Durum/kilit/anahtar dosyalarını yazarken: nesnenin Cache-Control'ü 0 olsun."""
    return {
        **supabase_headers(),
        "Content-Type": content_type,
        "Cache-Control": NO_CACHE_WRITE_VALUE,
        **extra,
    }


def supabase_get(url: str, **kw) -> "requests.Response":
    """Durum/kilit/anahtar dosyası OKUMASI: CDN önbelleğini atlar (başlık +
    her istekte benzersiz sorgu parametresi)."""
    headers = {**supabase_headers(), **NO_CACHE_REQUEST_HEADERS, **kw.pop("headers", {})}
    params = {**(kw.pop("params", None) or {}), CACHE_NONCE_PARAM: uuid.uuid4().hex}
    return requests.get(url, headers=headers, params=params, **kw)


def load_state() -> dict:
    url = f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{STATE_PATH}"
    r = supabase_get(url)
    if r.status_code == 200:
        return r.json()
    # Supabase Storage, henüz hiç yüklenmemiş bir dosya için 404 yerine
    # 400 de dönebiliyor (obje/klasör hiç oluşturulmamışsa) — ilk
    # çalıştırmada bu normal, boş state ile devam ediyoruz.
    if r.status_code in (400, 404):
        return {}
    raise_for_status_verbose(r)
    return {}


def save_state(state: dict) -> None:
    url = f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{STATE_PATH}"
    r = requests.put(
        url,
        headers=supabase_write_headers(**{"x-upsert": "true"}),
        data=json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8"),
    )
    raise_for_status_verbose(r)


# ---------- Instagram anahtarını otomatik yenileme ----------
# Instagram Login anahtarları 60 gün geçerli ve süresiz türü yok; ama geçerli
# (en az 24 saatlik) bir anahtar refresh_access_token ile her seferinde yeni 60
# günlük anahtara çevrilebiliyor. Sistem günde birkaç kez çalıştığı için 3 günde
# bir yenilemek anahtarı pratikte süresiz tutar. GitHub'ın GITHUB_TOKEN'ı depo
# sırlarını yazamadığından yenilenen anahtar, ÖZEL bir Supabase kovasında
# (SUPABASE_PRIVATE_BUCKET/token/ig_token.json) saklanır.

_TOKEN_CHARS_RE = re.compile(r"[A-Za-z0-9_.\-]+")


def _token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def ensure_private_bucket() -> bool:
    """Anahtar kovasının VAR ve ÖZEL (public: false) olduğundan emin olur.
    Yoksa service role ile oluşturur. Kova herkese açıksa ya da doğrulanamıyorsa
    False döner — o durumda anahtar kesinlikle oraya yazılmaz."""
    url = f"{SUPABASE_URL}/storage/v1/bucket/{SUPABASE_PRIVATE_BUCKET}"

    def _is_private() -> Optional[bool]:
        r = requests.get(url, headers=supabase_headers(), timeout=30)
        if r.status_code != 200:
            return None  # yok (Supabase bazen 400 bazen 404 döner) ya da okunamadı
        try:
            # Yalnız `public` açıkça False ise özel say; alan yoksa/belirsizse AÇIK say.
            return r.json().get("public") is False
        except Exception:  # noqa: BLE001
            return None

    status = _is_private()
    if status is None:
        # Yok: özel olarak oluştur. Zaten varsa (yarış) gelen hata yutulur,
        # aşağıda tekrar doğrulanır.
        r = requests.post(
            f"{SUPABASE_URL}/storage/v1/bucket",
            headers={**supabase_headers(), "Content-Type": "application/json"},
            data=json.dumps(
                {"id": SUPABASE_PRIVATE_BUCKET, "name": SUPABASE_PRIVATE_BUCKET, "public": False}
            ).encode("utf-8"),
            timeout=30,
        )
        if r.status_code in (200, 201):
            return True
        status = _is_private()
    if status is None:
        log(f"UYARI: özel anahtar kovası ({SUPABASE_PRIVATE_BUCKET}) oluşturulamadı/doğrulanamadı.")
        return False
    if status is False:
        log(
            f"UYARI: {SUPABASE_PRIVATE_BUCKET} kovası HERKESE AÇIK görünüyor; güvenlik için "
            f"anahtar oraya yazılmayacak ve yenileme yapılmayacak. Kovayı özel (public: false) yapın."
        )
        return False
    return True


def _load_token_file() -> Optional[dict]:
    url = f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_PRIVATE_BUCKET}/{TOKEN_PATH}"
    r = supabase_get(url, timeout=30)
    if r.status_code != 200:
        return None
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None


def _save_token_file(record: dict) -> None:
    url = f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_PRIVATE_BUCKET}/{TOKEN_PATH}"
    r = requests.put(
        url,
        headers=supabase_write_headers(**{"x-upsert": "true"}),
        data=json.dumps(record, ensure_ascii=False, indent=2).encode("utf-8"),
        timeout=30,
    )
    raise_for_status_verbose(r)


def _refresh_token(token: str) -> tuple:
    """Instagram'ın refresh_access_token ucunu çağırır → (yeni_anahtar, expires_in_sn).
    Hata olursa istisna fırlatır (çağıran yutar)."""
    r = requests.get(
        IG_REFRESH_URL,
        params={"grant_type": "ig_refresh_token", "access_token": token},
        timeout=30,
    )
    raise_for_status_verbose(r)
    data = r.json()
    new_token = data.get("access_token")
    if not new_token or not _TOKEN_CHARS_RE.fullmatch(new_token):
        raise RuntimeError("yenileme yanıtında geçerli bir anahtar yok")
    mask(new_token)  # kaydetmeden / kullanmadan ÖNCE maskele
    try:
        expires_in = int(data.get("expires_in") or TOKEN_DEFAULT_LIFETIME_SECONDS)
    except (TypeError, ValueError):
        expires_in = TOKEN_DEFAULT_LIFETIME_SECONDS
    return new_token, expires_in


def ensure_fresh_token(now: Optional[datetime] = None) -> str:
    """Kullanılacak Instagram anahtarını belirler ve gerekiyorsa yeniler.
    Kurallar: saklanan anahtar yalnız parmak izi şu anki GitHub sırrınınkiyle
    aynıysa kullanılır (farklıysa patron sırra yeni anahtar girmiştir → sır
    kullanılır, dosya sıfırlanır). refreshed_at 3 günden eskiyse (ya da
    bilinmiyorsa) yenilenir. Hiçbir hata çalıştırmayı düşürmez; eldeki anahtarla
    devam edilir. Dönen değer get_access_token()'ın de döndüreceği anahtardır."""
    global _active_token
    now = now or datetime.now(timezone.utc)
    mask(IG_SECRET_TOKEN)
    token = IG_SECRET_TOKEN
    _active_token = token
    fingerprint = _token_fingerprint(IG_SECRET_TOKEN)

    if is_system_user_token(IG_SECRET_TOKEN):
        # Süresiz sistem kullanıcısı anahtarı: yenileme ucu yalnız Instagram Login
        # anahtarları içindir; saklanacak/yenilenecek bir şey yok, sır doğrudan kullanılır.
        log("Süresiz sistem kullanıcısı anahtarı, yenileme gerekmiyor (graph.facebook.com kullanılacak).")
        return token

    try:
        private_ok = ensure_private_bucket()
    except Exception as exc:  # noqa: BLE001
        log(f"UYARI: özel anahtar kovası kontrol edilemedi ({exc}); GitHub sırrındaki anahtarla devam.")
        return token
    if not private_ok:
        return token  # güvenli saklama yeri yok: ne oku, ne yaz, ne yenile

    refreshed_at = None
    expires_at = None
    try:
        stored = _load_token_file()
    except Exception as exc:  # noqa: BLE001
        log(f"UYARI: saklanan anahtar okunamadı ({exc}); GitHub sırrındaki anahtarla devam.")
        return token

    stored_token = stored.get("access_token") if stored else None
    if (
        stored
        and stored.get("secret_fingerprint") == fingerprint
        and isinstance(stored_token, str)
        and _TOKEN_CHARS_RE.fullmatch(stored_token)
    ):
        token = stored_token
        mask(token)  # diskten gelen anahtar kullanılmadan ÖNCE maskelenir
        _active_token = token
        refreshed_at = _parse_iso(stored.get("refreshed_at"))
        expires_at = _parse_iso(stored.get("expires_at"))
        log("Saklanan (yenilenmiş) Instagram anahtarı kullanılıyor.")
    elif stored:
        log("GitHub sırrındaki anahtar değişmiş (parmak izi farklı): sırdaki anahtar kullanılacak, saklanan kayıt sıfırlanıyor.")

    due = refreshed_at is None or (now - refreshed_at) >= TOKEN_REFRESH_AFTER
    if not due:
        log(f"Anahtar taze (yenileme: {_iso(refreshed_at)}), yenileme gerekmiyor.")
        return token

    def _record(tok: str, r_at: Optional[datetime], e_at: Optional[datetime]) -> dict:
        return {
            "access_token": tok,
            "refreshed_at": _iso(r_at) if r_at else None,
            "expires_at": _iso(e_at) if e_at else None,
            "secret_fingerprint": fingerprint,
        }

    try:
        new_token, expires_in = _refresh_token(token)
    except Exception as exc:  # noqa: BLE001 - yenileme hatası çalıştırmayı düşürmemeli
        log(f"UYARI: Instagram anahtarı yenilenemedi ({exc}); eldeki anahtarla devam ediliyor.")
        if expires_at is not None and expires_at - now < TOKEN_WARN_BEFORE:
            days = max(0, (expires_at - now).days)
            print(f"::warning::Instagram anahtarı {days} gün içinde dolacak, yenilenemedi", flush=True)
        # Parmak izi farklıydı/dosya yoktuysa kaydı eldeki anahtarla (süre bilinmiyor) kur;
        # sonraki çalıştırmada yenileme yeniden denenir.
        if stored is None or stored.get("secret_fingerprint") != fingerprint:
            try:
                _save_token_file(_record(token, None, None))
            except Exception as save_exc:  # noqa: BLE001
                log(f"UYARI: anahtar kaydı yazılamadı ({save_exc}).")
        return token

    new_expires = now + timedelta(seconds=expires_in)
    try:
        _save_token_file(_record(new_token, now, new_expires))
    except Exception as exc:  # noqa: BLE001
        # Yazılamadıysa yeni anahtarı kaybetmemek için bu çalıştırmada yine de kullan.
        log(f"UYARI: yenilenen anahtar saklanamadı ({exc}); bu çalıştırmada kullanılacak.")
    token = new_token
    _active_token = token
    log(f"Instagram anahtarı yenilendi; yeni son kullanma: {_iso(new_expires)}.")
    return token


_held_lock_token: Optional[str] = None  # bu çalıştırmanın tuttuğu kilidin token'ı


def _lock_url() -> str:
    return f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{LOCK_PATH}"


def _lock_read(url: str):
    """Kilit dosyasını ÖNBELLEKSİZ okur → (yanıt, çözülmüş sözlük ya da None)."""
    r = supabase_get(url)
    data = None
    if r.status_code == 200:
        try:
            d = r.json()
            data = d if isinstance(d, dict) else None
        except Exception:  # noqa: BLE001
            data = None
    return r, data


def _lock_verify_owner(url: str, token: str, attempts: int = 3) -> bool:
    """Kilidi oluşturduktan sonra token'ın bizim olduğunu doğrular. Uyuşmazlıkta
    hemen "değil" demez: kısa aralıkla (1 sn) birkaç kez yeniden okur."""
    for i in range(attempts):
        _r, data = _lock_read(url)
        if data is not None and data.get("token") == token:
            return True
        if i < attempts - 1:
            time.sleep(1)
    return False


def _lock_cleanup_own(url: str, token: str) -> None:
    """acquire_lock başarısız dönerken: bu çalıştırmanın oluşturduğu (POST 2xx
    aldığı) ama sahipliği doğrulayamadığı kilit hâlâ duruyorsa sil — yoksa
    kimse tutmayan bir kilit 10 dk boyunca herkesi engeller. Dosyada BAŞKASININ
    token'ı varsa dokunma."""
    try:
        r, data = _lock_read(url)
    except Exception as exc:  # noqa: BLE001
        log(f"UYARI: yetim kilit kontrolü okunamadı ({type(exc).__name__}); silme deneniyor.")
        r, data = None, None
    if r is not None and r.status_code in (400, 404):
        return  # zaten yok
    if data is not None and data.get("token") != token:
        log("Kilit zaten başka bir çalıştırmanın; bizim yetim kilidimiz değil, silinmiyor.")
        return
    d = requests.delete(url, headers=supabase_headers())
    log(f"Bu çalıştırmanın doğrulanamayan kilidi silindi (HTTP {d.status_code}).")


def acquire_lock(timeout_s: int = 90) -> bool:
    """Aynı anda iki çalıştırmanın (ör. zamanlanmış tetikleme + elle test)
    aynı videoyu seçip iki kez paylaşmasını önlemek için basit bir Supabase
    tabanlı kilit. Kilit dosyası POST (upload, x-upsert:false) ile
    oluşturulmaya çalışılır — dosya zaten varsa bu istek başarısız olur
    (atomik "sadece yoksa oluştur"; PUT burada İŞE YARAMIYOR çünkü
    Supabase Storage'da PUT x-upsert bayrağından bağımsız her zaman
    üzerine yazıyor, test ederek doğrulandı). Kilit LOCK_STALE_SECONDS'tan
    eskiyse (önceki çalışma çökmüş demektir) devralınır; değilse kısa bir
    süre beklenip tekrar denenir.

    IR-4: kilit okumaları CDN önbelleğini atlar (supabase_get) — aksi halde
    kendi yazdığımız kilidi okuyunca eski token görülüp "bizim değil" sanılıyor,
    bayat sayılıp silinip yeniden oluşturuluyor, döngü süre dolana dek
    sürüyordu. Ayrıca: süre dolup False dönerken kendi oluşturduğumuz kilit
    duruyorsa silinir."""
    global _held_lock_token
    url = _lock_url()
    token = f"{os.getpid()}-{random.randint(0, 1_000_000)}"
    deadline = time.time() + timeout_s
    diag_logged = False
    del_logged = False
    unverified_logged = False
    created = False  # POST 2xx aldık ama sahipliği henüz doğrulayamadık
    while True:
        now = time.time()
        post = requests.post(
            url,
            headers=supabase_write_headers(**{"x-upsert": "false"}),
            data=json.dumps({"locked_at": now, "token": token}).encode("utf-8"),
        )
        wait = 5.0
        if post.status_code in (200, 201):
            created = True
            # Yarış koşuluna karşı doğrulama: kilidi biz mi tutuyoruz?
            if _lock_verify_owner(url, token):
                _held_lock_token = token
                return True
            if not unverified_logged:
                log("UYARI: kilit oluşturuldu ama okumada token doğrulanamadı (3 deneme); yeniden denenecek.")
                unverified_logged = True
        else:
            r, data = _lock_read(url)
            if not diag_logged:
                # Teşhis: kilit neden alınamıyor? (bir kez loglanır)
                log(
                    f"Kilit teşhis: oluşturma HTTP {post.status_code}: {redact_secrets(post.text)[:300]} | "
                    f"okuma HTTP {r.status_code}: {redact_secrets(r.text)[:300]}"
                )
                diag_logged = True
            if data is not None and data.get("token") == token:
                # Önceki turda oluşturup doğrulayamadığımız kendi kilidimiz.
                _held_lock_token = token
                return True
            if r.status_code in (400, 404):
                wait = 1.0  # kilit bu arada silinmiş; çabuk yeniden dene
            elif r.status_code == 200:
                try:
                    locked_at = float((data or {}).get("locked_at") or 0)
                except (TypeError, ValueError):
                    locked_at = 0.0
                if now - locked_at > LOCK_STALE_SECONDS:
                    d = requests.delete(url, headers=supabase_headers())
                    if not del_logged:
                        log(
                            f"Kilit teşhis: bayat kilit ({now - locked_at:.0f} sn eski) silme "
                            f"HTTP {d.status_code}: {redact_secrets(d.text)[:300]}"
                        )
                        del_logged = True
                    if time.time() < deadline:
                        continue
            # başka durum (5xx vb.): kilidi silme, bekle
        if time.time() >= deadline:
            if created:
                _lock_cleanup_own(url, token)
            return False
        time.sleep(min(wait, max(0.5, deadline - time.time())))


def release_lock() -> None:
    """Kilidi bırakır. Bu çalıştırma kilit almışsa YALNIZ dosyadaki token hâlâ
    bizimkiyse siler: biz uzun sürdüğümüz için kilit "bayat" sayılıp başkası
    devralmışsa onun kilidini silmeyiz. Token bilinmiyorsa ya da okunamıyorsa
    eski davranış (koşulsuz sil) — kilit asla takılı kalmasın."""
    global _held_lock_token
    url = _lock_url()
    token, _held_lock_token = _held_lock_token, None
    if token is not None:
        try:
            r, data = _lock_read(url)
        except Exception:  # noqa: BLE001
            r, data = None, None
        if r is not None and r.status_code in (400, 404):
            return  # zaten yok
        if data is not None and data.get("token") != token:
            log("UYARI: kilit artık bize ait değil (bayat sayılıp devralınmış); başkasının kilidi silinmiyor.")
            return
    requests.delete(url, headers=supabase_headers())


def _log_lock_state() -> None:
    """Kilit alınamadığında: kilit kimde, ne kadar eski, bayat mı? (gate logu)"""
    try:
        r, data = _lock_read(_lock_url())
    except Exception as exc:  # noqa: BLE001
        log(f"Kilit durumu okunamadı: {type(exc).__name__}")
        return
    if data is None:
        log(f"Kilit durumu: okuma HTTP {r.status_code}, içerik çözülemedi.")
        return
    try:
        age = time.time() - float(data.get("locked_at") or 0)
    except (TypeError, ValueError):
        log("Kilit durumu: locked_at geçersiz.")
        return
    stale = age > LOCK_STALE_SECONDS
    log(
        f"Kilit durumu: yaş {age:.0f} sn, bayat eşiği {LOCK_STALE_SECONDS} sn → "
        + ("BAYAT (bir sonraki denemede devralınmalı)" if stale else "bayat değil (kilit gerçekten tutuluyor)")
    )


def upload_video(local_path: Path, remote_name: str) -> str:
    url = f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/videos/{remote_name}"
    with open(local_path, "rb") as f:
        r = requests.put(
            url,
            headers={**supabase_headers(), "Content-Type": "video/mp4", "x-upsert": "true"},
            data=f,
        )
    raise_for_status_verbose(r)
    return f"{SUPABASE_URL}/storage/v1/object/public/{SUPABASE_BUCKET}/videos/{remote_name}"


def delete_video(remote_name: str) -> None:
    url = f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/videos/{remote_name}"
    requests.delete(url, headers=supabase_headers())


# ---------- Video kütüphanesi (GitHub Releases) ----------
#
# Videoların ORİJİNAL (işlenmemiş) halleri, bu reponun "video-library"
# adlı release'ine dosya (asset) olarak KALICI şekilde konur. Paylaşım
# zamanı gelince video buradan alınıp renklendirilerek paylaşılır;
# Instagram'dan tekrar tekrar indirilmez. (Önceden Supabase'te sources/
# klasöründe tutuluyordu ama ücretsiz planın 1 GB sınırı yüksek kaliteli
# tüm kütüphaneye yetmiyor; GitHub release dosyalarında pratik bir toplam
# boyut sınırı yok.)
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITHUB_REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "")
LIBRARY_TAG = "video-library"
_GH_API = "https://api.github.com"

# Supabase'teki eski kütüphane klasörü — yalnızca taşıma sonrası temizlik için.
SOURCE_PREFIX = "sources"

_library_cache: Optional[dict] = None  # {video_id: {"id": asset_id, "size": bayt}}
_release_id: Optional[int] = None


def _gh_headers(**extra) -> dict:
    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        **extra,
    }


def _library_release_id() -> int:
    global _release_id
    if _release_id is None:
        r = requests.get(f"{_GH_API}/repos/{GITHUB_REPOSITORY}/releases/tags/{LIBRARY_TAG}", headers=_gh_headers())
        if r.status_code == 404:
            r = requests.post(
                f"{_GH_API}/repos/{GITHUB_REPOSITORY}/releases",
                headers=_gh_headers(),
                json={
                    "tag_name": LIBRARY_TAG,
                    "name": "Video kütüphanesi",
                    "body": "Otomasyonun kullandığı orijinal videolar (en yüksek kalite). Elle düzenlemeyin.",
                    "prerelease": True,
                },
            )
        raise_for_status_verbose(r)
        _release_id = r.json()["id"]
    return _release_id


def library_list() -> dict:
    """Kütüphanedeki videoları {video_id: {"id": asset_id, "size": bayt}} olarak döndürür."""
    global _library_cache
    if _library_cache is None:
        found = {}
        page = 1
        while True:
            r = requests.get(
                f"{_GH_API}/repos/{GITHUB_REPOSITORY}/releases/{_library_release_id()}/assets",
                headers=_gh_headers(),
                params={"per_page": 100, "page": page},
            )
            raise_for_status_verbose(r)
            batch = r.json()
            for a in batch:
                if a["name"].endswith(".mp4"):
                    found[a["name"][:-4]] = {"id": a["id"], "size": a["size"]}
            if len(batch) < 100:
                break
            page += 1
        _library_cache = found
    return _library_cache


def library_get(video_id: str) -> Optional[bytes]:
    asset = library_list().get(video_id)
    if not asset:
        return None
    # İndirme isteği imzalı bir depolama URL'sine yönlendiriliyor; requests
    # başka bir alan adına yönlendirmede Authorization başlığını zaten
    # göndermiyor, bu doğru davranış.
    r = requests.get(
        f"{_GH_API}/repos/{GITHUB_REPOSITORY}/releases/assets/{asset['id']}",
        headers=_gh_headers(Accept="application/octet-stream"),
        timeout=120,
    )
    if r.status_code == 200 and len(r.content) > 100_000:
        return r.content
    log(f"UYARI: {video_id} kütüphaneden indirilemedi (HTTP {r.status_code}).")
    return None


def library_put(video_id: str, data: bytes) -> bool:
    lib = library_list()
    if video_id in lib:
        requests.delete(
            f"{_GH_API}/repos/{GITHUB_REPOSITORY}/releases/assets/{lib[video_id]['id']}",
            headers=_gh_headers(),
        )
        lib.pop(video_id, None)
    r = requests.post(
        f"https://uploads.github.com/repos/{GITHUB_REPOSITORY}/releases/{_library_release_id()}/assets",
        headers=_gh_headers(**{"Content-Type": "video/mp4"}),
        params={"name": f"{video_id}.mp4"},
        data=data,
        timeout=300,
    )
    if not r.ok:
        log(f"UYARI: {video_id} kütüphaneye yüklenemedi (HTTP {r.status_code}: {redact_secrets(r.text)[:200]}).")
        return False
    lib[video_id] = {"id": r.json()["id"], "size": len(data)}
    return True


def fetch_video_bytes_cached(candidate: dict) -> Optional[bytes]:
    """Video kütüphanede varsa Instagram'a hiç gitmeden oradan döndürür; yoksa
    (ör. hesaba sonradan eklenmiş yeni bir video) en yüksek kalitede bir kez
    indirip kütüphaneye ekler."""
    video_id = candidate["id"]
    cached = library_get(video_id)
    if cached:
        log(f"  {video_id}: kütüphanedeki video kullanıldı (Instagram'dan indirilmedi).")
        return cached
    data = fetch_video_bytes_best(candidate)
    if data:
        library_put(video_id, data)
    return data


def _cleanup_legacy_supabase_sources(migrated: set) -> None:
    """Kütüphaneye taşınmış videoların Supabase sources/ klasöründeki eski
    (çoğu düşük kaliteli) kopyalarını siler — Supabase'in 1 GB'lık alanı
    geçici paylaşım dosyaları için boş kalsın."""
    url = f"{SUPABASE_URL}/storage/v1/object/list/{SUPABASE_BUCKET}"
    r = requests.post(url, headers=supabase_headers(), json={"prefix": SOURCE_PREFIX, "limit": 1000})
    if r.status_code != 200:
        return
    stale = [
        f"{SOURCE_PREFIX}/{it['name']}"
        for it in r.json()
        if (it.get("name") or "").endswith(".mp4") and it["name"][:-4] in migrated
    ]
    for i in range(0, len(stale), 100):
        requests.delete(
            f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}",
            headers=supabase_headers(),
            json={"prefixes": stale[i:i + 100]},
        )
    if stale:
        log(f"Supabase'teki {len(stale)} eski kütüphane kopyası silindi (artık GitHub'da).")


def sync_library(videos: list, state: dict) -> None:
    """Hesaptaki TÜM orijinal videoları EN YÜKSEK kalitede bir kez indirip
    kütüphaneye koyar. Zaten kütüphanede olanlara dokunmaz."""
    posted_ids = set(state.get("_posted_ids", []))
    lib = library_list()
    originals = [v for v in videos if v["id"] not in posted_ids]
    todo = [v for v in originals if v["id"] not in lib]
    log(
        f"Kütüphane: {len(originals)} orijinal videonun {len(originals) - len(todo)} tanesi zaten "
        f"kütüphanede, {len(todo)} tanesi en yüksek kalitede indirilecek."
    )
    failed = []
    for i, v in enumerate(todo, 1):
        data, info = _fetch_best_with_info(v)
        if not data or not library_put(v["id"], data):
            failed.append(v["id"])
        else:
            log(
                f"  [{i}/{len(todo)}] {v['id']} kütüphaneye eklendi "
                f"({_fmt_info(info)}, {len(data) / 1e6:.1f} MB)."
            )
        # Instagram'a art arda seri istek atmamak için kısa, rastgele ara.
        time.sleep(random.uniform(3, 8))
    total_mb = sum(a["size"] for a in lib.values()) / 1e6
    log(
        f"Kütüphane güncel: {len(lib)} video, toplam {total_mb:.0f} MB. İndirilemeyen: {len(failed)}"
        f"{' (' + ', '.join(failed) + ')' if failed else ''}."
    )
    _cleanup_legacy_supabase_sources(set(lib))


def cleanup_old_videos(max_age_hours: int = 24) -> None:
    """videos/ altında max_age_hours'tan eski dosyaları siler (özellikle deneme modu artıkları için)."""
    url = f"{SUPABASE_URL}/storage/v1/object/list/{SUPABASE_BUCKET}"
    r = requests.post(url, headers=supabase_headers(), json={"prefix": "videos"})
    if r.status_code != 200:
        return
    now = datetime.now(timezone.utc)
    stale = []
    for item in r.json():
        created_at = item.get("created_at")
        name = item.get("name")
        if not created_at or not name:
            continue
        age_hours = (now - datetime.fromisoformat(created_at.replace("Z", "+00:00"))).total_seconds() / 3600
        if age_hours > max_age_hours:
            stale.append(f"videos/{name}")
    if stale:
        requests.delete(
            f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}",
            headers=supabase_headers(),
            json={"prefixes": stale},
        )
        log(f"{len(stale)} eski geçici video temizlendi.")


# ---------- Instagram Graph API yardımcıları ----------

def fetch_own_videos(limit: int = 50) -> list:
    """Kendi hesabındaki video/Reels medyalarını çeker (sayfalayarak)."""
    url = f"{get_graph_base()}/{IG_USER_ID}/media"
    params = {
        "fields": "id,media_type,media_product_type,media_url,caption,timestamp,permalink,like_count",
        "limit": limit,
        "access_token": get_access_token(),
    }
    items = []
    pages = 0
    while url:
        r = requests.get(url, params=params)
        raise_for_status_verbose(r)
        data = r.json()
        items.extend(data.get("data", []))
        url = data.get("paging", {}).get("next")
        params = None  # 'next' URL zaten tüm query'yi içeriyor
        pages += 1
    is_video = lambda it: it.get("media_type") == "VIDEO" or it.get("media_product_type") == "REELS"
    # media_url eksik olanları da havuza dahil ediyoruz — indirme anında
    # fetch_video_bytes() permalink üzerinden yedek yollarla indirmeyi dener.
    videos = [it for it in items if is_video(it) and it.get("permalink")]

    no_url = [it for it in videos if not it.get("media_url")]
    other_types = sorted({it.get("media_type", "?") for it in items if not is_video(it)})
    log(
        f"Toplam {len(items)} medya ({pages} sayfa) — {len(videos)} video/Reels bulundu, "
        f"{len(no_url)} tanesinde media_url eksik (indirme anında yedek yöntem denenecek), "
        f"diğer türler: {other_types or 'yok'}."
    )
    target_id = os.environ.get("TARGET_MEDIA_ID", "").strip()
    if target_id:
        found = next((it for it in items if it["id"] == target_id), None)
        log(f"HEDEF {target_id} ham liste verisi: {json.dumps(found, ensure_ascii=False) if found else 'LİSTEDE YOK'}")
        views = fetch_view_count(target_id)
        log(f"HEDEF {target_id} izlenme sayısı: {views}")

    return videos


def fetch_view_count(media_id: str) -> Optional[int]:
    """Insights API'den gerçek izlenme sayısını (views) çeker. Bu ayrı bir
    izin (instagram_business_manage_insights) gerektirir. Okunamazsa (HTTP
    hatası, ağ hatası, yanıtta views yok) None döner ve hatayı loglar — 0 ile
    ayrı tutulur ki gerçekten 0 izlenmiş video ile okunamayan (belki çok
    izlenmiş) video karışmasın."""
    url = f"{get_graph_base()}/{media_id}/insights"
    try:
        r = requests.get(url, params={"metric": "views", "access_token": get_access_token()})
    except requests.RequestException as exc:
        log(f"UYARI: {media_id} için izlenme alınamadı — ağ hatası: {redact_secrets(exc)[:300]}")
        return None
    if not r.ok:
        log(f"UYARI: {media_id} için izlenme alınamadı — HTTP {r.status_code}: {redact_secrets(r.text)[:300]}")
        return None
    try:
        data = r.json().get("data", [])
    except ValueError:
        return None
    for metric in data:
        if metric.get("name") == "views":
            values = metric.get("values", [])
            if values and values[0].get("value") is not None:
                return values[0]["value"]
    return None


_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}


def _fetch_download_url_from_html(permalink: str) -> Optional[str]:
    """Hızlı yol: sayfanın ham HTML'inde video linki gömülü mü diye bakar.
    Instagram'ın çoğu sayfası artık JS ile dolduğu için genelde boş döner,
    ama ücretsiz ve hızlı olduğu için önce bu denenir."""
    try:
        r = requests.get(permalink, headers=_BROWSER_HEADERS, timeout=20)
    except requests.RequestException:
        return None
    if not r.ok:
        return None
    html = r.text
    match = re.search(r'<meta property="og:video(?::secure_url)?" content="([^"]+)"', html)
    if match:
        return match.group(1).replace("&amp;", "&")
    match = re.search(r'"video_url":"([^"]+?)"', html)
    if match:
        try:
            return match.group(1).encode().decode("unicode_escape")
        except UnicodeDecodeError:
            return match.group(1)
    return None


def _download_bytes(url: str, referer: str = "https://www.instagram.com/", min_size: int = 100_000) -> Optional[bytes]:
    try:
        r = requests.get(url, headers={**_BROWSER_HEADERS, "Referer": referer}, timeout=60)
    except requests.RequestException:
        return None
    if not r.ok or len(r.content) < min_size:
        return None
    return r.content


def _mux_captured_groups(groups: list) -> Optional[bytes]:
    """Tarayıcıdan yakalanan bir veya birden fazla parça grubunu (video-only,
    audio-only veya zaten muxlanmış tek grup) tek bir oynatılabilir mp4'e
    dönüştürür. Instagram bazı videolarda ses ve görüntüyü ayrı
    SourceBuffer'lara (dolayısıyla ayrı fragmented mp4 akışlarına) veriyor;
    bunları ffmpeg ile birleştirmemiz gerekiyor."""
    if not groups:
        return None
    if len(groups) == 1:
        return groups[0]["body"]

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        inputs = []
        for i, g in enumerate(groups):
            p = tmp_path / f"part{i}.mp4"
            p.write_bytes(g["body"])
            inputs.append(p)

        video_idx = audio_idx = None
        for i, g in enumerate(groups):
            mime = g["mime"].lower()
            if "audio" in mime and audio_idx is None:
                audio_idx = i
            elif audio_idx != i and video_idx is None:
                video_idx = i
        if video_idx is None:
            video_idx = max(range(len(groups)), key=lambda i: groups[i]["body"].__len__())
        if audio_idx is None or audio_idx == video_idx:
            return groups[video_idx]["body"]

        out_path = tmp_path / "muxed.mp4"
        cmd = [
            "ffmpeg", "-y",
            "-i", str(inputs[video_idx]),
            "-i", str(inputs[audio_idx]),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c", "copy", "-shortest",
            str(out_path),
        ]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except Exception as exc:
            log(f"  tarayıcı teşhis: ses/görüntü birleştirme (mux) hatası: {exc}")
            return groups[video_idx]["body"]
        if r.returncode != 0 or not out_path.exists():
            log(f"  tarayıcı teşhis: mux başarısız, sadece video akışı kullanılacak. ffmpeg: {r.stderr[-500:]}")
            return groups[video_idx]["body"]
        log("  tarayıcı teşhis: ses ve görüntü akışları başarıyla birleştirildi (mux).")
        return out_path.read_bytes()


def _select_best_dash_representations(html: str) -> Optional[dict]:
    """Sayfa HTML'ine JS tarafından gömülen DASH manifestini (video_dash_manifest)
    ayrıştırıp en yüksek bant genişlikli video ve ses temsillerinin BaseURL'lerini
    döndürür. Bu URL'ler kendinden imzalı (self-signed) olduğundan normal bir
    requests.get() ile, tarayıcı oturumu/çerez gerekmeden indirilebiliyor —
    doğrulandı: 540x960 yerine gerçek 1080x1920'yi bu şekilde alabiliyoruz."""
    key = '"video_dash_manifest":"'
    idx = html.find(key)
    if idx == -1:
        return None
    start = idx + len(key)
    end = start
    while True:
        end = html.find('"', end + 1)
        if end == -1:
            return None
        if html[end - 1] != "\\":
            break
    raw = html[start:end]
    raw = (
        raw.replace("\\u003C", "<")
        .replace("\\u003E", ">")
        .replace("\\/", "/")
        .replace("\\n", "\n")
        .replace('\\"', '"')
    )
    # Instagram bazı videolarda 1440x2560, hatta daha yükseğini de sunuyor —
    # Reels için zaten fazlasıyla yeterli olan 1080x1920'nin üzerine çıkmak
    # hem gereksiz hem de işlenmiş dosyayı Supabase'in obje boyutu limitini
    # aşacak kadar büyütebiliyor (denendi: "Payload too large" hatası). Bu
    # yüzden bu tavanın altındaki EN İYİ kaliteyi seçiyoruz.
    MAX_VIDEO_HEIGHT = 1920

    reps = re.findall(r"<Representation\b([^>]*)>(.*?)</Representation>", raw, re.DOTALL)
    best_video = None
    best_video_capped = None
    best_audio = None
    for attrs, body in reps:
        base_url_m = re.search(r"<BaseURL>([^<]+)</BaseURL>", body)
        if not base_url_m:
            continue
        url = base_url_m.group(1).replace("&amp;", "&")
        mime_m = re.search(r'mimeType="([^"]*)"', attrs)
        mime = mime_m.group(1) if mime_m else ""
        bandwidth_m = re.search(r'\bbandwidth="(\d+)"', attrs)
        bandwidth = int(bandwidth_m.group(1)) if bandwidth_m else 0
        # Not: "width" niteliğini regex'le ararken "bandwidth" içindeki
        # "width" alt dizesiyle karışmaması için harf öncesi olmadığını
        # kontrol ediyoruz.
        width_m = re.search(r'(?<![a-zA-Z])width="(\d+)"', attrs)
        height_m = re.search(r'\bheight="(\d+)"', attrs)
        entry = {
            "url": url,
            "bandwidth": bandwidth,
            "width": int(width_m.group(1)) if width_m else None,
            "height": int(height_m.group(1)) if height_m else None,
        }
        if "video" in mime:
            if not best_video or bandwidth > best_video["bandwidth"]:
                best_video = entry
            if (entry["height"] or 0) <= MAX_VIDEO_HEIGHT and (
                not best_video_capped or bandwidth > best_video_capped["bandwidth"]
            ):
                best_video_capped = entry
        elif "audio" in mime and (not best_audio or bandwidth > best_audio["bandwidth"]):
            best_audio = entry
    chosen_video = best_video_capped or best_video
    if not chosen_video:
        return None
    return {"video": chosen_video, "audio": best_audio}


def _fetch_video_bytes_via_browser(permalink: str) -> Optional[bytes]:
    """media_url'in Graph API'de olmadığı videolar için: gerçek bir
    (headless) tarayıcı ile sayfayı yükleyip JS tarafından gömülen DASH
    manifestini okur ve sunulan kalite seviyeleri arasından EN YÜKSEK bant
    genişlikli video + ses temsillerini seçip doğrudan indirir.

    Not: bu veri sadece gerçek bir tarayıcıda JS çalıştırılınca oluşuyor —
    düz bir requests.get() ile sayfa HTML'inde bulunmuyor (test edildi).
    Ama Instagram'ın kendi oynatıcısının seçtiği/oynattığı akışı yakalamaya
    çalışmak (önceki yöntem) EN DÜŞÜK kaliteyi veriyordu, çünkü adaptif
    bitrate algoritması bağlantıyı test etmek için başlangıçta bilerek en
    düşük kaliteyi seçiyor (ör. 540x960). Bunun yerine manifesti kendimiz
    okuyup en iyi kaliteyi (ör. 1080x1920) seçiyoruz — hem daha hızlı hem
    çok daha kaliteli."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        log("UYARI: playwright kurulu değil, tarayıcı tabanlı indirme atlanıyor.")
        return None

    html = None
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as exc:
                if "Executable doesn't exist" not in str(exc):
                    raise
                # Tarayıcı artık her çalıştırmada peşin kurulmuyor (Actions
                # dakikası harcıyordu; videolar zaten kütüphanede) — yalnızca
                # gerçekten gerektiğinde, o an kuruluyor.
                log("Headless tarayıcı kurulu değil, şimdi kuruluyor...")
                subprocess.run(
                    [sys.executable, "-m", "playwright", "install", "--with-deps", "chromium"],
                    check=True,
                )
                browser = p.chromium.launch()
            page = browser.new_page(user_agent=_BROWSER_HEADERS["User-Agent"])
            try:
                page.goto(permalink, timeout=30000, wait_until="domcontentloaded")
                page.wait_for_timeout(2500)
                html = page.content()
            except Exception as exc:
                log(f"UYARI: tarayıcı ile sayfa yükleme hatası: {exc}")
            browser.close()
    except Exception as exc:
        log(f"UYARI: tarayıcı başlatma hatası: {exc}")
        return None

    if not html:
        return None

    reps = _select_best_dash_representations(html)
    if not reps:
        log("  tarayıcı teşhis: sayfada DASH manifesti bulunamadı.")
        return None

    video_rep = reps["video"]
    video_body = _download_bytes(video_rep["url"], min_size=20_000)
    if not video_body:
        log("  tarayıcı teşhis: en yüksek kaliteli video akışı indirilemedi.")
        return None
    log(
        f"  tarayıcı teşhis: video akışı indirildi "
        f"({video_rep.get('width')}x{video_rep.get('height')}, bw={video_rep['bandwidth']}), "
        f"boyut {len(video_body)} bayt"
    )

    groups = [{"mime": "video/mp4", "body": video_body}]
    audio_rep = reps.get("audio")
    if audio_rep:
        audio_body = _download_bytes(audio_rep["url"], min_size=1_000)
        if audio_body:
            log(f"  tarayıcı teşhis: ses akışı indirildi, boyut {len(audio_body)} bayt")
            groups.append({"mime": "audio/mp4", "body": audio_body})
        else:
            log("  tarayıcı teşhis: ses akışı indirilemedi, sessiz video kullanılacak.")

    return _mux_captured_groups(groups)


def fetch_video_bytes(candidate: dict) -> Optional[bytes]:
    """Kaynak videonun dosya içeriğini (bytes) döndürür. Önce Graph API'nin
    verdiği media_url'i, sonra sayfanın ham HTML'ini, en son (en yavaş ama
    en güvenilir) headless tarayıcıyı dener. Bazı çok yüksek performanslı
    videolar için Graph API media_url hiç vermiyor, bu yüzden bu zincir var."""
    if candidate.get("media_url"):
        b = _download_bytes(candidate["media_url"])
        if b:
            return b

    permalink = candidate.get("permalink")
    if not permalink:
        return None

    url = _fetch_download_url_from_html(permalink)
    if url:
        b = _download_bytes(url)
        if b:
            return b

    b = _fetch_video_bytes_via_browser(permalink)
    if b:
        return b

    log(f"UYARI: {candidate['id']} için hiçbir yöntemle video indirilemedi.")
    return None


def _probe_info(src: str) -> Optional[dict]:
    """Dosya yolu ya da URL için {"w", "h", "dur"} döndürür."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height:format=duration", "-of", "json", src],
            capture_output=True, text=True, timeout=60,
        )
        j = json.loads(r.stdout)
        st = j["streams"][0]
        return {"w": int(st["width"]), "h": int(st["height"]), "dur": float(j["format"]["duration"])}
    except Exception:
        return None


def _probe_bytes_info(data: bytes) -> Optional[dict]:
    with tempfile.NamedTemporaryFile(suffix=".mp4") as f:
        f.write(data)
        f.flush()
        return _probe_info(f.name)


def _fmt_info(info: Optional[dict]) -> str:
    return f"{info['w']}x{info['h']}, {info['dur']:.1f} sn" if info else "?"


def _fetch_best_with_info(candidate: dict) -> tuple:
    """Videonun Instagram'da OYNATILAN sürümünün en yüksek kalitesini
    (bytes, info) olarak döndürür.

    İki kaynak var:
    - Graph API'nin media_url'i: çoğu videoda düşük/orta kalite (360p/720p)
      veriyor; üstelik bazı videolarda yüklenen HAM dosyayı veriyor — ör.
      Instagram'da sonu kırpılmış bir videonun kırpılmamış hali (sonunda
      CapCut kapanışı duran sürüm).
    - Sayfadaki DASH manifesti: Instagram'ın gerçekten oynattığı sürüm,
      tüm kalite seviyeleriyle (1080x1920'ye kadar en iyisini seçiyoruz).

    Süreleri 1 saniyeden fazla farklıysa media_url'deki kırpılmamış hal
    demektir, DASH sürümü kullanılır. Süreler aynıysa çözünürlüğü yüksek
    olan seçilir."""
    mu = dash = None
    if candidate.get("media_url"):
        b = _download_bytes(candidate["media_url"])
        if b:
            mu = (b, _probe_bytes_info(b))
    if candidate.get("permalink"):
        b = _fetch_video_bytes_via_browser(candidate["permalink"])
        if b:
            dash = (b, _probe_bytes_info(b))

    if mu and dash and mu[1] and dash[1]:
        if abs(mu[1]["dur"] - dash[1]["dur"]) > 1.0:
            log(
                f"  {candidate['id']}: media_url sürümü ({_fmt_info(mu[1])}) ile Instagram'da oynatılan "
                f"sürüm ({_fmt_info(dash[1])}) farklı uzunlukta — oynatılan sürüm kullanılıyor."
            )
            return dash
        return max((mu, dash), key=lambda o: (o[1]["w"] * o[1]["h"], len(o[0])))
    if dash:
        return dash
    if mu:
        return mu
    b = fetch_video_bytes(candidate)  # son çare: eski zincir (HTML yolu dahil)
    return (b, _probe_bytes_info(b)) if b else (None, None)


def fetch_video_bytes_best(candidate: dict) -> Optional[bytes]:
    return _fetch_best_with_info(candidate)[0]


def create_media_container(video_url: str, caption: str, trial: bool = False) -> str:
    url = f"{get_graph_base()}/{IG_USER_ID}/media"
    data = {
        "media_type": "REELS",
        "video_url": video_url,
        "caption": caption,
        "access_token": get_access_token(),
    }
    if trial:
        # Instagram uygulamasındaki "Deneme" özelliğinin API karşılığı:
        # Reels ilk başta yalnızca takipçi olmayanlara gösterilir, profilde
        # görünmez. MANUAL: sen manuel olarak "herkese aç" demeden yaygınlaşmaz.
        data["trial_params"] = json.dumps({"graduation_strategy": "MANUAL"})
    r = requests.post(url, data=data)
    raise_for_status_verbose(r)
    return r.json()["id"]


def wait_until_ready(creation_id: str, timeout: int = 600, interval: int = 10) -> None:
    url = f"{get_graph_base()}/{creation_id}"
    waited = 0
    while waited < timeout:
        r = requests.get(url, params={"fields": "status_code,status", "access_token": get_access_token()})
        raise_for_status_verbose(r)
        data = r.json()
        code = data.get("status_code")
        if code == "FINISHED":
            return
        if code == "ERROR":
            raise RuntimeError(f"Instagram video işleme hatası: {data}")
        time.sleep(interval)
        waited += interval
    raise TimeoutError("Instagram video işleme zaman aşımına uğradı")


def publish_media(creation_id: str) -> str:
    url = f"{get_graph_base()}/{IG_USER_ID}/media_publish"
    r = requests.post(url, data={"creation_id": creation_id, "access_token": get_access_token()})
    raise_for_status_verbose(r)
    return r.json()["id"]


# ---------- Video işleme ----------

def _distinct_enough(params: dict, last: Optional[dict]) -> bool:
    """Aynı video ikinci/üçüncü kez remix'lenirken bir önceki sefere göre
    gözle görülür şekilde farklı çıksın diye — sürekli rastgele sayılarla
    zaten pratikte birebir aynı çıkması imkansıza yakın, ama yine de en az
    bir parametrenin belirgin biçimde farklı olduğunu garanti ediyoruz."""
    if not last:
        return True
    return (
        abs(params["crop_pct"] - last.get("crop_pct", 0)) > 0.01
        or abs(params["brightness"] - last.get("brightness", 0)) > 0.015
        or abs(params["contrast"] - last.get("contrast", 1)) > 0.04
        or abs(params["saturation"] - last.get("saturation", 1)) > 0.04
        or abs(params["speed"] - last.get("speed", 1)) > 0.01
    )


def process_video(src: Path, dst: Path, last_params: Optional[dict] = None) -> dict:
    """Videoyu renk/kontrast varyasyonu + hafif keskinlik/vinyet ile işler ve
    hafif hız değişimi uygular. Üst yazı yok.

    Not: Yatay çevirme (hflip) kasıtlı olarak kullanılmıyor — kaynak videonun
    içine gömülü yazılar varsa çevirmede ters/okunmaz hale geliyordu.

    last_params verilirse (aynı video daha önce remix'lenmişse), üretilen
    parametrelerin ondan belirgin şekilde farklı olması garanti edilir —
    aynı kaynak video yeniden kullanıldığında (kaynak artık önbellekten
    geliyor) her seferinde görünürde de farklı bir remix çıksın diye.
    Kullanılan parametreler, çağıran tarafından state'e kaydedilmek üzere
    döndürülür."""
    for _ in range(8):
        crop_pct = round(random.uniform(0.94, 0.98), 3)
        brightness = round(random.uniform(-0.04, 0.04), 3)
        contrast = round(random.uniform(0.92, 1.12), 3)
        saturation = round(random.uniform(0.9, 1.15), 3)
        unsharp_amount = round(random.uniform(0.3, 0.7), 2)
        vignette_angle = round(random.uniform(math.pi / 12, math.pi / 8), 3)
        speed = round(random.uniform(0.97, 1.04), 3)
        params = {
            "crop_pct": crop_pct,
            "brightness": brightness,
            "contrast": contrast,
            "saturation": saturation,
            "unsharp_amount": unsharp_amount,
            "vignette_angle": vignette_angle,
            "speed": speed,
        }
        if _distinct_enough(params, last_params):
            break

    filters = []
    filters.append(f"crop=iw*{crop_pct}:ih*{crop_pct}")
    # Kaynak videonun çözünürlüğünü büyütmüyoruz (upscale kalite kaybına yol
    # açıyordu) — sadece x264'ün gerektirdiği gibi çift sayıya yuvarlıyoruz.
    filters.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
    filters.append(f"eq=brightness={brightness}:contrast={contrast}:saturation={saturation}")

    # Hafif keskinlik ve çok hafif kenar kararması (vinyet) — belirgin/dikkat
    # çekici olmayacak kadar hafif tutuluyor.
    filters.append(f"unsharp=5:5:{unsharp_amount}:5:5:0.0")
    filters.append(f"vignette={vignette_angle}")

    filter_chain = ",".join(filters)

    cmd = [
        "ffmpeg", "-y", "-i", str(src),
        "-vf", f"{filter_chain},setpts={1 / speed:.4f}*PTS",
        "-af", f"atempo={speed}",
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
    ]
    # Artık kaynağı gerçek yüksek çözünürlükte (1080x1920'ye kadar) indirdiğimiz
    # için uzun videolarda sabit CRF çıktısı Supabase'in obje boyutu limitini
    # ("Payload too large") aşabiliyor. Videonun süresine göre bir üst bitrate
    # sınırı (VBV) uygulayıp toplam boyutu güvenli bir tavanın altında tutuyoruz
    # — kısa videolarda bu tavana hiç dokunulmuyor, kalite CRF'ten geliyor.
    duration = _probe_duration_seconds(src)
    audio_bitrate = 192_000
    if duration and duration > 0:
        max_upload_bytes = 45 * 1024 * 1024
        target_total_bps = (max_upload_bytes * 8) / duration
        video_bitrate_cap = max(int(target_total_bps - audio_bitrate), 800_000)
        cmd += ["-maxrate", str(video_bitrate_cap), "-bufsize", str(video_bitrate_cap * 2)]
    cmd += [
        "-c:a", "aac", "-b:a", "192k",
        str(dst),
    ]
    subprocess.run(cmd, check=True)
    return params


def _probe_duration_seconds(path: Path) -> Optional[float]:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=30, check=True,
        )
        return float(r.stdout.strip())
    except Exception:
        return None


VIEW_COUNT_CACHE_TTL = 6 * 3600  # saniye


def get_view_counts(state: dict, videos: list) -> dict:
    """Her video için gerçek izlenme sayısını döndürür. state'te 6 saatten
    taze bir değer varsa tekrar API çağrısı yapmadan onu kullanır — 121 video
    için her 30 dakikalık çalıştırmada 121 ekstra çağrı yapmamak için.
    Okunamayan video için değer None olur ve ÖNBELLEĞE YAZILMAZ (bir sonraki
    çalıştırmada yeniden denenir)."""
    cache = state.setdefault("_view_counts", {})
    now = int(time.time())
    counts = {}
    for v in videos:
        vid = v["id"]
        cached = cache.get(vid)
        if cached and now - cached.get("fetched_at", 0) < VIEW_COUNT_CACHE_TTL:
            counts[vid] = cached["views"]
        else:
            views = fetch_view_count(vid)
            if views is not None:
                cache[vid] = {"views": views, "fetched_at": now}
            counts[vid] = views
    return counts


# ---------- Ana akış ----------

# GitHub Actions'ın kendi dokümantasyonu, yoğunluk zamanlarında zamanlanmış
# (schedule) tetiklemelerin SAATLERCE gecikebildiğini (hatta düşürülebildiğini)
# belirtiyor — gerçekten de gece 01:00-05:00 TSİ gibi saatlerde tetiklenen
# çalıştırmalar gözlemlendi. Cron dakikasını kaydırmak yeterli olmadığı için,
# script'in kendisine bir güvenlik ağı ekliyoruz: GitHub HANGİ SAATTE
# tetiklerse tetiklesin, zamanlanmış bir çalıştırma bu pencerenin dışındaysa
# paylaşım yapmayı reddediyor. Elle tetiklemeler (workflow_dispatch, test
# amaçlı) bu kısıtlamaya tabi değil.
POSTING_WINDOW_START = (8, 30)   # TSİ (Europe/Istanbul)
POSTING_WINDOW_END = (21, 0)     # TSİ


def _within_posting_window() -> bool:
    now = _tr_now()
    start = now.replace(hour=POSTING_WINDOW_START[0], minute=POSTING_WINDOW_START[1], second=0, microsecond=0)
    end = now.replace(hour=POSTING_WINDOW_END[0], minute=POSTING_WINDOW_END[1], second=0, microsecond=0)
    return start <= now <= end


# 25/gün civarı paylaşım Instagram'dan "otomatik davranış" uyarısı almamıza
# yol açtı; artık günde yalnızca 4-6 paylaşım yapılıyor.
DAILY_TARGET_RANGE = (4, 6)
# Günün paylaşım saatleri bu aralığın TAMAMINA rastgele dağıtılıyor —
# "ilk post hep sabah, son post hep akşam" gibi bir kalıp yok. Bitiş, sert
# pencere sonundan (POSTING_WINDOW_END) biraz önce tutuluyor ki yoklama
# gecikmesi + jitter yüzünden son slot pencere dışına kaçmasın.
SLOT_RANGE = ((9, 0), (20, 40))
# Aynı gün içindeki iki paylaşım arasında en az bu kadar süre olur (planlanan
# saatler arasında; dış tetikleyici gecikse bile art arda paylaşım yapılmaz).
MIN_GAP_MINUTES = 100
# Bir önceki günün paylaşım saatlerine bu kadar dakikadan yakın saat
# seçilmez — ardışık günlerde "hep aynı saatlerde paylaşım" oluşmasın diye.
AVOID_PREV_DAY_MINUTES = 25


def _tr_now() -> datetime:
    return datetime.now(ZoneInfo("Europe/Istanbul"))


def _minute_of_day(ts: int) -> int:
    t = datetime.fromtimestamp(ts, ZoneInfo("Europe/Istanbul"))
    return t.hour * 60 + t.minute


def _slot_span_minutes() -> int:
    (h1, m1), (h2, m2) = SLOT_RANGE
    return (h2 * 60 + m2) - (h1 * 60 + m1)


def _min_gap_minutes(target: int) -> int:
    """Hedef paylaşım sayısına göre en az aralık (dakika). 4-7 paylaşımda
    MIN_GAP_MINUTES (100); daha çoğunda aralığa sığacak kadar küçülür. Hem gün
    planı hem çalışma anındaki aralık kontrolü AYNI değeri kullanır."""
    return max(1, min(MIN_GAP_MINUTES, _slot_span_minutes() // max(1, target)))


# Çalışma anında, iki GERÇEK paylaşım arasındaki en az süre planlanan aralıktan
# bu kadar dakika az sayılır: yoklama 15 dk'da bir + en çok 4 dk bekleme
# yüzünden bir paylaşım slotundan ~19 dk sonra çıkabilir; aralık tam
# _min_gap_minutes olarak katı uygulanırsa bu gecikmeler zincirleme birikip
# 7. paylaşımı 21:00'in ötesine itiyordu (300 günlük simülasyonda 2 gün).
# Planlanan slotlar yine birbirinden en az _min_gap_minutes uzaktır; bu pay
# yalnız art arda (biriken) slotların seri paylaşılmasını engelleyen
# çalışma anı kontrolünü gevşetir.
RUNTIME_GAP_GRACE_MINUTES = 20


def _runtime_min_gap_seconds(target: int) -> int:
    return max(1, _min_gap_minutes(target) - RUNTIME_GAP_GRACE_MINUTES) * 60


def _plan_daily_slots(target: int, prev_slots: Optional[list] = None) -> list:
    """Günün paylaşım saatlerini (epoch saniye) günün ilk yoklamasında bir kez
    rastgele belirler: SLOT_RANGE'in tamamına dağılır, aralarında en az
    _min_gap_minutes(target) olur ve bir önceki günün saatlerinin
    ±AVOID_PREV_DAY_MINUTES yakınına denk gelmez.

    Yapıcı yöntem: toplam "boşluk" (aralık − (n−1)×en_az_aralık) n rastgele
    noktaya bölünüp i. noktaya i×en_az_aralık eklenir; böylece plan HER ZAMAN
    geçerli çıkar (7 slotta rastgele-ret yöntemi neredeyse hiç başaramıyordu).
    Dünün saatlerinden kaçınma sığmazsa kademeli gevşetilir ve loglanır."""
    now = _tr_now()
    lo, _hi = SLOT_RANGE
    range_start = now.replace(hour=lo[0], minute=lo[1], second=0, microsecond=0)
    start_ts = int(range_start.timestamp())
    span = _slot_span_minutes() * 60
    gap = _min_gap_minutes(target) * 60
    slack = span - (target - 1) * gap
    prev_minutes = [_minute_of_day(t) for t in (prev_slots or [])]

    def sample() -> list:
        pts = sorted(random.randint(0, slack) for _ in range(target))
        return [start_ts + p + i * gap for i, p in enumerate(pts)]

    def far_enough(slots: list, avoid_min: int) -> bool:
        return all(
            abs(_minute_of_day(t) - pm) >= avoid_min
            for t in slots for pm in prev_minutes
        )

    if prev_minutes:
        for avoid_min in (AVOID_PREV_DAY_MINUTES, 15, 5):
            for _ in range(3000):
                slots = sample()
                if far_enough(slots, avoid_min):
                    if avoid_min != AVOID_PREV_DAY_MINUTES:
                        log(f"Not: dünün saatlerinden kaçınma ±{AVOID_PREV_DAY_MINUTES} dk yerine "
                            f"±{avoid_min} dk'ya gevşetildi ({target} slot sığmadı).")
                    return slots
        log(f"Not: dünün saatlerinden kaçınma sığmadı ({target} slot), yalnızca aralık kuralı uygulandı.")
    return sample()


def _fmt_slots(slots: list) -> str:
    tz = ZoneInfo("Europe/Istanbul")
    return ", ".join(datetime.fromtimestamp(t, tz).strftime("%H:%M") for t in slots)


def _decide_auto_batch_size(daily: dict) -> int:
    """Dış zamanlayıcı sık aralıklarla (ör. 15-30 dakikada bir) "yoklama"
    yapıyor. Günün ilk yoklamasında o günün paylaşım sayısı ve saatleri
    rastgele planlanıyor (4-6 normal; daily_top_plus_random modunda bunlara
    EK 1 çok izlenen → 5-7); sonraki her yoklamada, saati gelmiş ama henüz
    paylaşılmamış bir slot varsa TEK video paylaşılıyor. Böylece her gün
    farklı saatlerde, aralıklı ve az sayıda paylaşım yapılıyor."""
    if "slots" not in daily:
        top_mode = MEDIA_SELECTION == DAILY_TOP_MODE
        normal = random.randint(*DAILY_TARGET_RANGE)
        target = normal + (DAILY_TOP_COUNT if top_mode else 0)
        target = max(1, min(target, DAILY_PUBLISH_LIMIT))
        daily["target"] = target
        daily["slots"] = _plan_daily_slots(target, daily.get("prev_slots"))
        if top_mode:
            daily["top_slot_index"] = random.randrange(target)
            daily.setdefault("top_done", False)
            top_at = _fmt_slots([daily["slots"][daily["top_slot_index"]]])
            log(f"Bugünün planı ({target} video, çok izlenen saat {top_at}): "
                f"{_fmt_slots(daily['slots'])} TSİ")
        else:
            log(f"Bugünün paylaşım planı ({target} video): {_fmt_slots(daily['slots'])} TSİ")

    # Dış zamanlayıcı hatalı/geç tetiklerse bile gece paylaşım olmasın diye
    # SERT kontrol — pencere dışındaysa direkt 0.
    if not _within_posting_window():
        return 0

    # Günlük sert tavan (gate'te de uygulanır; ağır iş boşuna başlamasın).
    if daily["count"] >= DAILY_PUBLISH_LIMIT:
        return 0

    now_ts = time.time()
    due = sum(1 for t in daily["slots"] if t <= now_ts)
    if daily["count"] >= due:
        upcoming = [t for t in daily["slots"] if t > now_ts]
        if upcoming:
            log(f"Sıradaki planlı paylaşım: {_fmt_slots(upcoming[:1])} TSİ")
        return 0

    # Yoklamalar bir süre atlanıp birden fazla slot birikmiş olsa bile art
    # arda paylaşım yapmıyoruz; son paylaşımdan bu yana en az aralık
    # (planla AYNI taban değer, _min_gap_minutes; yoklama gecikmesi payı
    # RUNTIME_GAP_GRACE_MINUTES düşülerek) geçmediyse bekleniyor (biriken slot
    # sonraki yoklamalarda eritilir).
    last = daily.get("last_post_at")
    if last and now_ts - last < _runtime_min_gap_seconds(daily.get("target", len(daily["slots"]))):
        return 0

    return 1


JITTER_MAX_SECONDS = 240  # 4 dakika


def _load_daily(state: dict) -> dict:
    daily = state.get("_daily", {})
    # Runner UTC'de çalışıyor; gün sınırı Türkiye saatine göre olmalı.
    today = _tr_now().date().isoformat()
    if daily.get("date") != today:
        # Dünün saatlerini sakla ki bugünün planı onlara yakın düşmesin.
        daily = {"date": today, "count": 0, "prev_slots": daily.get("slots", [])}
    return daily


# ---------- Bakım/teşhis: lock_selftest (IR-4) ----------
# Gerçek lock.json / processed.json'a DOKUNMAZ; yalnızca state/lock-selftest.json
# üzerinde, Supabase Storage okumalarının önbellekten eski içerik döndürüp
# döndürmediğini iki yöntemle (önbelleksiz = yeni, önbellekli = eski) ölçer.

LOCK_SELFTEST_PATH = "state/lock-selftest.json"
_SELFTEST_HEADERS = ("cache-control", "age", "cf-cache-status", "etag", "last-modified")
SELFTEST_POLL_MAX_SECONDS = 70
SELFTEST_POLL_STEP_SECONDS = 5


def _selftest_hdrs(r) -> str:
    h = getattr(r, "headers", None) or {}
    low = {str(k).lower(): v for k, v in h.items()}
    return " ".join(f"{k}={low.get(k, '-')}" for k in _SELFTEST_HEADERS)


def _selftest_read(url: str, cached: bool):
    """cached=False: yeni yöntem (supabase_get). cached=True: ESKİ yöntem —
    düz GET, önbellek atlatma yok → (token etiketi ya da None, yanıt)."""
    r = requests.get(url, headers=supabase_headers()) if cached else supabase_get(url)
    label = None
    if r.status_code == 200:
        try:
            tok = (r.json() or {}).get("token")
            label = str(tok).split("-", 1)[0] if tok else None
        except Exception:  # noqa: BLE001
            label = None
    return label, r


def _lock_selftest() -> bool:
    url = f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{LOCK_SELFTEST_PATH}"
    run_id = uuid.uuid4().hex[:6]
    results = []  # (aşama, yöntem, beklenen, dönen)

    def tok(label: str) -> str:
        return f"{label}-{run_id}"

    def body(label: str) -> bytes:
        return json.dumps({"locked_at": time.time(), "token": tok(label)}).encode("utf-8")

    def check(stage: str, expected: Optional[str]) -> None:
        for cached in (False, True):
            got, r = _selftest_read(url, cached)
            method = "önbellekli(eski)" if cached else "önbelleksiz(yeni)"
            verdict = "GÜNCEL" if got == expected else "ESKİ/FARKLI"
            results.append((stage, cached, expected, got))
            log(
                f"[lock_selftest] aşama={stage} okuma={method} HTTP={r.status_code} "
                f"dönen={got} beklenen={expected} sonuç={verdict} {_selftest_hdrs(r)}"
            )

    def drop() -> int:
        return requests.delete(url, headers=supabase_headers()).status_code

    log(f"[lock_selftest] başladı (koşu {run_id}); yalnız {LOCK_SELFTEST_PATH} kullanılır, lock.json/processed.json'a dokunulmaz.")
    try:
        drop()
        p = requests.post(url, headers=supabase_write_headers(**{"x-upsert": "false"}), data=body("A"))
        log(f"[lock_selftest] A yazıldı (POST, Cache-Control={NO_CACHE_WRITE_VALUE}) HTTP={p.status_code}")
        check("A-ilk-yazma", "A")

        p = requests.put(url, headers=supabase_write_headers(**{"x-upsert": "true"}), data=body("B"))
        log(f"[lock_selftest] B üzerine yazıldı (PUT upsert) HTTP={p.status_code}")
        check("B-ustune-yazma", "B")

        d = drop()
        p = requests.post(url, headers=supabase_write_headers(**{"x-upsert": "false"}), data=body("C"))
        log(f"[lock_selftest] C: sil(HTTP={d})+yaz(POST) HTTP={p.status_code}")
        check("C-sil-yaz", "C")

        d = drop()
        old_hdrs = {**supabase_headers(), "Content-Type": "application/json", "x-upsert": "false"}
        p = requests.post(url, headers=old_hdrs, data=body("D"))
        log(f"[lock_selftest] D: sil(HTTP={d})+yaz(POST, Cache-Control BAŞLIĞI YOK = eski yazma) HTTP={p.status_code}")
        check("D-eski-yazma-basligi", "D")

        # Önbellekli okumanın güncele dönmesi ne kadar sürüyor?
        got, _r = _selftest_read(url, True)
        waited = 0
        while got != "D" and waited < SELFTEST_POLL_MAX_SECONDS:
            time.sleep(SELFTEST_POLL_STEP_SECONDS)
            waited += SELFTEST_POLL_STEP_SECONDS
            got, _r = _selftest_read(url, True)
        if waited == 0:
            log("[lock_selftest] önbellekli okuma baştan güncel döndü (bu nesne için önbellek etkisi yok).")
        elif got == "D":
            log(f"[lock_selftest] önbellekli okuma ~{waited} sn sonra güncele döndü.")
        else:
            log(f"[lock_selftest] önbellekli okuma {SELFTEST_POLL_MAX_SECONDS} sn sonra da ESKİ döndü (dönen={got}).")
    finally:
        d = drop()
        log(f"[lock_selftest] test dosyası silindi (HTTP={d}).")
    for cached in (False, True):
        got, r = _selftest_read(url, cached)
        log(
            f"[lock_selftest] silme sonrası okuma={'önbellekli(eski)' if cached else 'önbelleksiz(yeni)'} "
            f"HTTP={r.status_code} dönen={got} (beklenen: 404/400) {_selftest_hdrs(r)}"
        )
    fresh_ok = all(g == e for (_s, c, e, g) in results if not c)
    stale_seen = any(g != e for (_s, c, e, g) in results if c)
    log(
        f"[lock_selftest] ÖZET: önbelleksiz okumalar hep güncel mi? {'EVET' if fresh_ok else 'HAYIR'} | "
        f"önbellekli (eski yöntem) okuma eski içerik döndürdü mü? {'EVET' if stale_seen else 'HAYIR'}"
    )
    return fresh_ok


def _gate() -> bool:
    """Ucuz ön kontrol (workflow'un "gate" işi): şu an paylaşım yapılacak mı?

    Dış zamanlayıcı 15 dakikada bir tetikliyor ama günde yalnızca 4-6
    tetiklemede gerçekten paylaşım yapılıyor. Eskiden her tetiklemede ffmpeg/
    bağımlılık kurulumu + rastgele bekleme yapılıyordu (~6 dk/çalıştırma) ve
    private repo'nun aylık 2000 dakikalık ücretsiz Actions kotası 5 günde
    bitiyordu. Artık karar bu hafif adımda veriliyor; ağır kurulum yalnızca
    gerçekten paylaşım yapılacaksa çalışıyor."""
    if os.environ.get("POSTS_PER_RUN", "1").strip().lower() != "auto":
        return True  # elle tetikleme / bakım komutları her zaman çalışır
    if not acquire_lock(timeout_s=45):
        log("Başka bir çalıştırma sürüyor (kilit alınamadı), bu yoklama atlanıyor.")
        _log_lock_state()
        return False
    try:
        state = load_state()
        daily = _load_daily(state)
        n = _decide_auto_batch_size(daily)
        state["_daily"] = daily  # günün planı ilk yoklamada burada yazılır
        save_state(state)
    finally:
        release_lock()
    log("Planlı paylaşım saati geldi, paylaşım işi başlatılıyor." if n else "Bu yoklamada paylaşım yok.")
    return n > 0


def main() -> None:
    if os.environ.get("LOCK_SELFTEST", "false").strip().lower() in ("1", "true", "yes"):
        # Bakım/teşhis: paylaşım yapmaz, gerçek kilit/durum dosyalarına dokunmaz.
        _lock_selftest()
        out = os.environ.get("GITHUB_OUTPUT")
        if out and os.environ.get("GATE_ONLY", "false").strip().lower() in ("1", "true", "yes"):
            with open(out, "a") as f:
                f.write("post=false\n")  # ağır repost işi başlamasın
        return

    if os.environ.get("GATE_ONLY", "false").strip().lower() in ("1", "true", "yes"):
        post = _gate()
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a") as f:
                f.write(f"post={'true' if post else 'false'}\n")
        return

    # Dış zamanlayıcı sabit bir kadansla (15 dakikada bir) tetikliyor; gerçek
    # paylaşım anları bu sabit ızgaraya (:03/:18/:33/:48) denk gelmesin diye
    # paylaşımdan önce kısa, rastgele bir bekleme uyguluyoruz. (Bekleme de
    # Actions dakikası harcadığı için kısa tutuluyor.)
    if os.environ.get("POSTS_PER_RUN", "").strip().lower() == "auto":
        jitter = random.uniform(0, JITTER_MAX_SECONDS)
        log(f"Tetikleme kadansını bulanıklaştırmak için {jitter:.0f} saniye bekleniyor.")
        time.sleep(jitter)

    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and not _within_posting_window():
        now_tr = datetime.now(ZoneInfo("Europe/Istanbul")).strftime("%H:%M")
        log(
            f"UYARI: zamanlanmış tetikleme beklenen saat aralığının "
            f"({POSTING_WINDOW_START[0]:02d}:{POSTING_WINDOW_START[1]:02d}-"
            f"{POSTING_WINDOW_END[0]:02d}:{POSTING_WINDOW_END[1]:02d} TSİ) dışında geldi "
            f"(şu an {now_tr} TSİ, muhtemelen GitHub'ın gecikmesi) — bu çalıştırma atlanıyor."
        )
        return

    # Zamanlanmış (cron) ve elle tetiklenen çalıştırmalar aynı ana denk
    # gelirse, ikisi de aynı "henüz kullanılmamış" videoyu seçip iki kez
    # paylaşabiliyordu (state okuma/yazma arasında yarış durumu). Bunu
    # önlemek için tüm state okuma/seçme/yazma süresince basit bir kilit
    # tutuyoruz.
    # ÖNEMLİ: bu süre LOCK_STALE_SECONDS'tan (600s) uzun olmalı — kısaysa,
    # gerçekten sıkışmış (ör. runner çökmesiyle serbest bırakılmamış) bir
    # kilit hiçbir zaman "bayat" eşiğine ulaşmadan bu bekleme süresi
    # dolup vazgeçiliyor, yani otomatik kendini onarma hiç devreye girmiyor.
    if not acquire_lock(timeout_s=LOCK_STALE_SECONDS + 60):
        log("UYARI: başka bir çalıştırma zaten sürüyor (kilit alınamadı), bu çalıştırma atlanıyor.")
        return
    try:
        try:
            ensure_fresh_token()
        except Exception as exc:  # noqa: BLE001 - yenileme asla çalıştırmayı düşürmemeli
            log(f"UYARI: anahtar yenileme adımı hata verdi ({exc}); GitHub sırrındaki anahtarla devam.")
        _run()
    finally:
        release_lock()


def _run() -> None:
    cleanup_old_videos()
    state = load_state()

    if os.environ.get("RESET_CYCLE", "false").strip().lower() in ("1", "true", "yes"):
        # Bakım komutu: geçmiş test karmaşasını (farklı modların birbirine
        # karışmasından kalan last_cycle_used/_cycle izlerini) temizler,
        # top_viewed_cycle'ı sıfırdan, temiz bir turla başlatır.
        for entry in state.values():
            if isinstance(entry, dict):
                for k in ("last_cycle_used", "last_top_cycle_used", "last_random_cycle_used"):
                    entry.pop(k, None)
        for k in ("_cycle", "_top_cycle", "_random_cycle"):
            state.pop(k, None)
        state.pop("_history", None)
        save_state(state)
        log("Tur takibi sıfırlandı, bir sonraki çalıştırma en yüksek izlenmeliden başlayacak.")
        return

    posted_ids = set(state.get("_posted_ids", []))

    if os.environ.get("SYNC_LIBRARY", "false").strip().lower() in ("1", "true", "yes"):
        # Bakım komutu: tüm videoları kütüphaneye indirir, paylaşım yapmaz.
        sync_library(fetch_own_videos(), state)
        return

    daily = _load_daily(state)

    # POSTS_PER_RUN="auto" (dış zamanlayıcının kullandığı mod): script her
    # "yoklama" çağrısında KENDİSİ karar veriyor — şimdi paylaşım yapsın mı,
    # yapacaksa kaç video? Günde 4-6 video, her gün rastgele planlanan farklı
    # saatlerde paylaşılıyor (bkz. _decide_auto_batch_size). Sabit bir sayı verilirse (ör. testte
    # "3") o sayı olduğu gibi kullanılır.
    posts_per_run_raw = os.environ.get("POSTS_PER_RUN", "1").strip().lower()
    if posts_per_run_raw == "auto":
        posts_per_run = _decide_auto_batch_size(daily)
        if posts_per_run == 0:
            log("Bu yoklamada paylaşım yapılmayacak (planlı saat henüz gelmedi).")
            state["_daily"] = daily  # _decide_auto_batch_size günün planını state'e yazmış olabilir
            save_state(state)
            return
        log(f"Bu yoklamada {posts_per_run} video paylaşılacak (otomatik tempo).")
    else:
        posts_per_run = max(1, int(posts_per_run_raw))

    videos_all = fetch_own_videos()
    if not videos_all:
        log("Hesapta video bulunamadı.")
        return

    # Tur (cycle) matematiğinde bir uç durum vardı: bir batch içinde o anki
    # turda kalan son video paylaşılınca, hemen ardından tur ilerleyip AYNI
    # videoyu (yeni turda "henüz kullanılmadı" sayılarak) bu kez tekrar
    # seçebiliyordu — yani aynı video aynı çalıştırmada arka arkaya iki kez
    # paylaşılabiliyordu. Bu setle, bu çalıştırmada zaten paylaşılmış bir
    # orijinali kesin olarak bir daha seçmiyoruz (tur mantığından bağımsız).
    already_posted_originals = set()

    posted_this_run = 0
    for i in range(posts_per_run):
        if not DRY_RUN and daily["count"] >= DAILY_PUBLISH_LIMIT:
            log(f"Bugün için günlük paylaşım limiti ({DAILY_PUBLISH_LIMIT}) zaten doldu, atlanıyor.")
            break
        if posts_per_run > 1:
            log(f"--- Bu çalıştırmada {i + 1}/{posts_per_run}. video ---")
        ok = _post_one(state, videos_all, posted_ids, daily, already_posted_originals)
        if not ok:
            break
        posted_this_run += 1
        if DRY_RUN:
            # Deneme modu sadece önizleme amaçlı, tek video yeterli —
            # state'e hiçbir şey yazılmadığı için döngü tekrar aynı videoyu
            # seçerdi.
            break

    if posts_per_run > 1:
        log(f"Bu çalıştırmada toplam {posted_this_run} video paylaşıldı.")


# ---------- daily_top_plus_random: günlük 1 çok izlenen + rastgele 300 bin altı ----------

def _legacy_used_in_current_cycle(state: dict, vid: str) -> bool:
    """Eski top_viewed_cycle turunda (state["_cycle"]) bu video zaten
    paylaşılmış mı? Yeni modun ilk turuna geçişte son günlerde paylaşılanlar
    hemen tekrar gelmesin diye kullanılır."""
    entry = state.get(vid)
    if not isinstance(entry, dict):
        return False
    if "last_cycle_used" in entry:
        used_at = entry["last_cycle_used"]
    elif entry.get("repost_count", 0) > 0:
        used_at = 0  # eski mantıkla aynı: başka modla paylaşılmış → tur 0'da kullanıldı
    else:
        return False
    return used_at >= state.get("_cycle", 0)


def _pool_turn(state: dict, pool: list, cycle_key: str, used_key: str):
    """Bir havuzun (çok izlenen ya da rastgele) tur durumunu state'i DEĞİŞTİRMEDEN
    hesaplar. Döner: (bu turda kullanılmamış videolar, geçerli tur no, yazılacak
    değişiklikler [(video_id|None, anahtar, değer)]). Hepsi kullanılmışsa tur +1
    olur ve havuzun tamamı döner. Havuz ilk kez kullanılıyorsa (cycle_key yok) tur
    1 olarak başlar; eski turda paylaşılmış videolar "1. turda kullanıldı" sayılır."""
    changes = []
    cycle = state.get(cycle_key)
    used_at = {}
    if cycle is None:
        cycle = 1
        changes.append((None, cycle_key, 1))
        for v in pool:
            if used_key not in state.get(v["id"], {}) and _legacy_used_in_current_cycle(state, v["id"]):
                used_at[v["id"]] = 1
                changes.append((v["id"], used_key, 1))
    fresh = [
        v for v in pool
        if used_at.get(v["id"], state.get(v["id"], {}).get(used_key, 0)) < cycle
    ]
    if not fresh and pool:
        cycle += 1
        changes.append((None, cycle_key, cycle))
        fresh = list(pool)
    return fresh, cycle, changes


def _apply_changes(state: dict, changes: list) -> None:
    for vid, key, value in changes:
        if vid is None:
            state[key] = value
        else:
            entry = state.get(vid)
            if not isinstance(entry, dict):
                entry = {"repost_count": 0}
            entry[key] = value
            state[vid] = entry


# Günün çok izleneni için güvenlik payı: bir sonraki paylaşım, son slot saatinden
# (SLOT_RANGE sonu, 20:40) bu kadar dakika öncesinden sonraya düşüyorsa "sığmaz"
# sayılır ve çok izlenen hemen yapılır. Gün sonuna yakın slotların az yoklama
# şansı var (son slot ~tek yoklama) ve atlanan yoklama / 45-120 dk kesinti
# sırasında kaybolan slotlar yüzünden top kaybolabiliyordu; pay büyütülünce
# top gün sonuna bırakılmaz (simülasyon: bkz. rapor).
TOP_SAFETY_MARGIN_MINUTES = 150


def _no_more_post_fits_today(daily: dict) -> bool:
    """Bu paylaşımdan sonra bugün başka bir paylaşım güvenle sığar mı? Sığmazsa
    (kalan plan slotu yok, günlük tavan dolacak ya da bir sonraki paylaşım — slotu
    ve çalışma anı aralığı dikkate alınarak — son slot saatinden güvenlik payı
    kadar önceyi geçecek) günün çok izleneni ŞİMDİ yapılmalı. Plansız (slotsuz)
    günde False."""
    slots = daily.get("slots")
    if not slots:
        return False
    nxt = daily.get("count", 0) + 1
    if nxt >= len(slots) or nxt >= DAILY_PUBLISH_LIMIT:
        return True
    target = daily.get("target", len(slots))
    earliest = max(slots[nxt], time.time() + _runtime_min_gap_seconds(target))
    hi = SLOT_RANGE[1]
    deadline = _tr_now().replace(hour=hi[0], minute=hi[1], second=0, microsecond=0).timestamp()
    return earliest > deadline - TOP_SAFETY_MARGIN_MINUTES * 60


def _is_top_turn(daily: dict) -> bool:
    """Şu paylaşım günün "çok izlenen" paylaşımı mı? Günde tam bir tane: plandaki
    top_slot_index'e gelince (ya da o slot kaçmışsa — ör. havuz boştu — sonraki
    ilk fırsatta); ayrıca atlanan yoklamalar yüzünden bu paylaşımdan sonra bugün
    başka paylaşım sığmayacaksa hemen (günün çok izleneni kaybolmasın). Plansız
    (elle) çalıştırmada günün ilk paylaşımı çok izlenendir."""
    if daily.get("top_done"):
        return False
    if "top_slot_index" not in daily:
        return True
    if daily.get("count", 0) >= daily["top_slot_index"]:
        return True
    return _no_more_post_fits_today(daily)


def _select_daily_top_plus_random(state: dict, videos: list, want_top: bool):
    """Aday sırasını ve seçim bağlamını döndürür (state'e YAZMAZ; yazılacaklar
    sel["changes"] içinde, DRY_RUN değilse çağıran uygular).
    videos: kendi paylaşımlarımız elenmiş, view_count alanı dolu orijinal videolar."""
    top_pool = sorted(
        (v for v in videos if (v.get("view_count") or 0) >= TOP_MIN_VIEWS),
        key=lambda v: v.get("view_count") or 0, reverse=True,
    )
    rand_pool = [v for v in videos if (v.get("view_count") or 0) < TOP_MIN_VIEWS]
    log(f"İzlenmesi {TOP_MIN_VIEWS} ve üzeri video sayısı: {len(top_pool)} "
        f"({TOP_MIN_VIEWS} altı: {len(rand_pool)}, toplam aday: {len(videos)})")

    use_top = want_top
    if want_top and not top_pool:
        log(f"UYARI: {TOP_MIN_VIEWS} ve üzeri izlenmiş video yok; bu paylaşım rastgele havuzdan yapılacak.")
        use_top = False
    elif not want_top and not rand_pool:
        log(f"UYARI: {TOP_MIN_VIEWS} altı izlenmiş video yok; bu paylaşım çok izlenen havuzundan yapılacak.")
        use_top = True

    if use_top:
        ordered, cycle, changes = _pool_turn(state, top_pool, "_top_cycle", "last_top_cycle_used")
        ordered.sort(key=lambda v: v.get("view_count") or 0, reverse=True)
        sel = {"kind": "top", "cycle_key": "_top_cycle", "used_key": "last_top_cycle_used"}
    else:
        ordered, cycle, changes = _pool_turn(state, rand_pool, "_random_cycle", "last_random_cycle_used")
        random.shuffle(ordered)
        sel = {"kind": "random", "cycle_key": "_random_cycle", "used_key": "last_random_cycle_used"}
    sel.update(cycle=cycle, changes=changes, is_daily_top=bool(want_top and use_top))
    return ordered, sel


def _upload_error_is_video_specific(exc: Exception) -> bool:
    """Supabase yükleme hatası videoya özgü mü (ör. dosya çok büyük, HTTP 413)?
    Diğer her şey (5xx, 401/403, bağlantı/zaman aşımı) altyapı sorunudur."""
    resp = getattr(exc, "response", None)
    if resp is None:
        return False
    if getattr(resp, "status_code", None) == 413:
        return True
    return "payload too large" in str(getattr(resp, "text", "")).lower()


# Bir video FARKLI yoklamalarda bu kadar kez indirilemezse (altyapı hatası
# sayılmaz: yalnız "indirilemedi" sonucu) o turda "denendi" işaretlenir ve sıra
# bir sonrakine geçer. Başarılı bir indirme sayacı sıfırlar.
DOWNLOAD_FAIL_LIMIT = 3
# Bir yoklamada (daily_top_plus_random) kanal başına en çok kaç adayın indirilmesi
# denenir. Kesintide yüzlerce yavaş indirme denemesi iş akışının 90 dk sınırını
# aşmasın diye: çok izlenen kanalında 6, normal (rastgele) kanalında 12. Sınır
# yüzünden denenmeyen adaylar işaretlenmez.
MAX_TOP_ATTEMPTS_PER_RUN = 6
MAX_NORMAL_ATTEMPTS_PER_RUN = 12


def _bump_download_fail(state: dict, v: dict, mark_fn) -> None:
    """İndirilemedi sayacını artırır; sınıra gelince videoyu mark_fn ile bu turda
    'denendi' işaretler ve sayacı siler. (DRY_RUN'da çağrılmaz.)"""
    entry = state.get(v["id"])
    if not isinstance(entry, dict):
        entry = {"repost_count": 0}
    n = entry.get("download_fail_count", 0) + 1
    if n >= DOWNLOAD_FAIL_LIMIT:
        log(f"UYARI: {v['id']} {n} ayrı yoklamada indirilemedi, bu turda atlanıyor.")
        entry.pop("download_fail_count", None)
        state[v["id"]] = entry
        mark_fn(v)
    else:
        entry["download_fail_count"] = n
        state[v["id"]] = entry


def _post_one(state: dict, videos_all: list, posted_ids: set, daily: dict, already_posted_originals: set,
              force_normal: bool = False, _ctx: Optional[dict] = None) -> bool:
    """Tek bir video seçer, indirir, işler ve (deneme modu değilse) paylaşır.
    Başarılı olursa state'i günceller ve True, uygun/indirilebilir video
    kalmadıysa False döner. force_normal: daily_top_plus_random'da günün çok
    izleneni için bu çağrıda çok izlenen havuzuna bakma (aynı yoklamada top
    havuzunun tüm adayları başarısız olunca normal paylaşıma düşmek için)."""
    # Yoklama bağlamı (yedek normal çağrıyla paylaşılır): bu yoklamada en az bir
    # video başarıyla indirildi mi ve o zamana dek ertelenen sayaç artışları.
    ctx = _ctx if _ctx is not None else {"downloaded": False, "pending": []}
    # Kendi attığımız (remix'lenmiş) videoları asla yeniden kaynak olarak
    # seçme — hem daha önce paylaştığımız medya ID'lerini hem de sabit
    # caption'ımızla eşleşen videoları eliyoruz (ikisi de kendi paylaşımımız
    # olduğunu gösterir). already_posted_originals, bu ÇALIŞTIRMADA zaten
    # paylaşılmış orijinalleri (tur matematiğinden bağımsız olarak) eler.
    videos = [
        v for v in videos_all
        if v["id"] not in posted_ids
        and v["id"] not in already_posted_originals
        and not (CAPTION_SUFFIX and (v.get("caption") or "").strip() == CAPTION_SUFFIX.strip())
    ]

    if not videos:
        log("Paylaşılacak uygun video kalmadı.")
        return False

    cycle = state.get("_cycle", 0)
    sel = None  # yalnız daily_top_plus_random'da dolar

    if MEDIA_SELECTION == "top_viewed_cycle":
        # İzlenmesi en yüksekten en düşüğe doğru sırayla paylaşır (eşiğin
        # altındakiler hiç dahil edilmez). Bu turda kullanılmamış en yüksek
        # izlenmeli video seçilir; hiçbiri kalmadıysa yeni bir tur başlatıp
        # baştan (en yüksek izlenmeliden) devam eder.
        view_counts = get_view_counts(state, videos)
        for v in videos:
            v["view_count"] = view_counts.get(v["id"]) or 0  # eski mod: okunamayan 0 sayılır
        by_views = sorted(videos, key=lambda v: v.get("view_count", 0), reverse=True)
        top15 = "\n".join(
            f"  {v.get('view_count')} — {v['id']} — {v.get('permalink')}" for v in by_views[:15]
        )
        log(f"En yüksek 15 izlenme değeri:\n{top15}")
        pool = [v for v in videos if (v.get("view_count") or 0) >= MIN_VIEW_COUNT]
        pool.sort(key=lambda v: v.get("view_count", 0), reverse=True)

        def cycle_used_at(v):
            entry = state.get(v["id"], {})
            if "last_cycle_used" in entry:
                return entry["last_cycle_used"]
            if entry.get("repost_count", 0) > 0:
                # Bu video başka bir modla (ör. most_liked) zaten paylaşılmış —
                # bu turda tekrar seçilmesin, bir sonraki turda uygun olsun.
                return 0
            return -1

        ordered = [v for v in pool if cycle_used_at(v) < cycle]
        if not ordered and pool:
            cycle += 1
            state["_cycle"] = cycle
            ordered = pool
    elif MEDIA_SELECTION == DAILY_TOP_MODE:
        view_counts = get_view_counts(state, videos)
        # İzlenmesi okunamayan video ne çok izlenen turuna ne rastgele havuza
        # alınır (çok izlenen biri "300 bin altı" sanılıp yanlış havuzdan çıkmasın).
        unknown = [v for v in videos if view_counts.get(v["id"]) is None]
        if unknown:
            log(f"izlenmesi okunamadı, bu çalıştırmada atlandı: {len(unknown)} video")
        videos = [v for v in videos if view_counts.get(v["id"]) is not None]
        for v in videos:
            v["view_count"] = view_counts[v["id"]]
        ordered, sel = _select_daily_top_plus_random(state, videos, False if force_normal else _is_top_turn(daily))
        if not DRY_RUN:  # DENEME MODUNDA state'e hiçbir şey yazılmaz
            _apply_changes(state, sel["changes"])
    elif MEDIA_SELECTION == "most_liked":
        ordered = [v for v in videos if state.get(v["id"], {}).get("repost_count", 0) < MAX_REPOSTS_PER_VIDEO]
        ordered.sort(key=lambda v: v.get("like_count", 0), reverse=True)
    else:
        ordered = [v for v in videos if state.get(v["id"], {}).get("repost_count", 0) < MAX_REPOSTS_PER_VIDEO]
        random.shuffle(ordered)

    if not ordered:
        if sel is not None:
            log("Paylaşılacak uygun video kalmadı (çok izlenen ve rastgele havuzlar boş).")
        elif MEDIA_SELECTION == "top_viewed_cycle":
            log(f"{MIN_VIEW_COUNT} üzeri izlenmeye sahip video bulunamadı.")
        else:
            log("Tüm videolar limit sayısı kadar remix'lenmiş. MAX_REPOSTS_PER_VIDEO'yu artırmayı düşünebilirsin.")
        return False

    # Sıradaki en uygun videodan başlayıp, indirilip İŞLENEBİLEN bir video
    # bulana kadar dener (media_url yoksa yedek yöntemler çalışır, indirilen
    # dosya ffmpeg ile açılamazsa da sıradaki video denenir — tek bir video
    # yüzünden çalıştırma boşa gitmez).
    candidate = None
    public_url = None
    remote_name = None
    chosen_edit_params = None
    def _mark_attempted(v):
        # Bir video hiçbir yöntemle indirilemiyorsa (ör. kalıcı olarak
        # erişilemez/silinmiş), state'te hiçbir zaman "kullanıldı"
        # işaretlenmediği için tur (cycle) ilerledikçe TEK kalan aday haline
        # gelip her batch'i tek başına tıkıyordu ("zehirli video"). Başarısız
        # denemeleri de bu turda "denendi" olarak işaretleyip turun ilerlemesini
        # sağlıyoruz — video bir sonraki turda tekrar denenebilir.
        # DENEME MODUNDA state'e hiçbir şey yazılmaz (tekrar tekrar güvenle
        # test edilebilsin diye) — bu işaretleme de o kurala uyuyor.
        if DRY_RUN:
            return
        if sel is not None:
            _apply_changes(state, [(v["id"], sel["used_key"], sel["cycle"])])
        elif MEDIA_SELECTION == "top_viewed_cycle":
            entry = state.get(v["id"], {"repost_count": 0})
            entry["last_cycle_used"] = cycle
            state[v["id"]] = entry

    # Hata ayrımı (altyapı mı, videoya özgü mü?):
    # - ffmpeg'in açamadığı video / Supabase'in "çok büyük" dediği video:
    #   o videoya özgü KALICI hata → hemen "bu turda denendi" işaretlenir.
    # - Video indirilemedi: belirsiz (video silinmiş de olabilir, Instagram/
    #   kütüphane erişimi kesik de) → işaret ERTELENİR; yalnız bu yoklamada
    #   sonradan başka bir video başarıyla işlenirse (altyapı sağlam demektir)
    #   işaretlenir. Hepsi birden başarısızsa altyapı sorunu sayılır, işaret yok.
    # - Supabase yükleme/ağ hatası (413 dışı): altyapı → işaret YOK, bu yoklama
    #   sonlandırılır, bir sonraki yoklamada aynı sıradan yeniden denenir.
    # Böylece kısa bir kesinti tur sırasını bozmaz (T01'e geri dönmez).
    pending_marks = []
    marked_now = False
    counts_changed = False

    def _note_download_failed(v) -> bool:
        """İndirme sayacı artışı, aynı yoklamada (yedek çağrı dahil) en az bir video
        BAŞARIYLA indirildiyse yazılır — yoksa tüm indirmeler düşmüştür (altyapı
        kesintisi), hiçbir sayaç artmaz. Başarı gelene dek artışlar ertelenir."""
        if DRY_RUN:
            return False
        if ctx["downloaded"]:
            _bump_download_fail(state, v, _mark_attempted)
            return True
        ctx["pending"].append((v, _mark_attempted))
        return False

    channel_limit = None
    if sel is not None:
        channel_limit = MAX_TOP_ATTEMPTS_PER_RUN if sel["kind"] == "top" else MAX_NORMAL_ATTEMPTS_PER_RUN
    attempts = 0
    limit_hit = False

    for v in ordered:
        if channel_limit is not None and attempts >= channel_limit:
            limit_hit = True
            log(f"Deneme sınırına ulaşıldı ({channel_limit} aday); kalan {len(ordered) - attempts} aday "
                "bu yoklamada denenmedi, işaretlenmedi.")
            break
        attempts += 1
        data = fetch_video_bytes_cached(v)
        if not data:
            log(f"UYARI: {v['id']} indirilemedi, sıradaki video deneniyor.")
            pending_marks.append(v)
            counts_changed = _note_download_failed(v) or counts_changed
            continue
        if not ctx["downloaded"]:
            # Ağ/kütüphane çalışıyor: önceki ertelenmiş indirme başarısızlıkları gerçek sayılır.
            ctx["downloaded"] = True
            counts_changed = counts_changed or bool(ctx["pending"])
            for pv, mark_fn in ctx["pending"]:
                _bump_download_fail(state, pv, mark_fn)
            ctx["pending"] = []
        if not DRY_RUN and isinstance(state.get(v["id"]), dict) and "download_fail_count" in state[v["id"]]:
            del state[v["id"]]["download_fail_count"]  # başarılı indirme sayacı sıfırlar

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "source.mp4"
            dst = Path(tmp) / "processed.mp4"
            src.write_bytes(data)
            last_params = state.get(v["id"], {}).get("last_edit_params")
            try:
                chosen_edit_params = process_video(src, dst, last_params)
            except subprocess.CalledProcessError as exc:
                log(f"UYARI: {v['id']} işlenemedi (ffmpeg hatası: {exc}), sıradaki video deneniyor.")
                _mark_attempted(v)
                marked_now = True
                continue
            remote_name = f"{v['id']}-{int(time.time())}.mp4"
            try:
                public_url = upload_video(dst, remote_name)
            except requests.RequestException as exc:
                if _upload_error_is_video_specific(exc):
                    log(f"UYARI: {v['id']} Supabase'e yüklenemedi, videoya özgü hata ({exc}), sıradaki video deneniyor.")
                    _mark_attempted(v)
                    marked_now = True
                    continue
                log(f"UYARI: Supabase yükleme/ağ hatası, altyapı sorunu sayıldı ({exc}); "
                    "video işaretlenmedi, bu yoklama sonlandırılıyor (sonraki yoklamada aynı sıradan denenecek).")
                return False
            log(f"Video Supabase'e yüklendi: {public_url}")
        candidate = v
        break

    if not candidate:
        log("Uygun videolardan hiçbiri indirilip işlenemedi.")
        if pending_marks:
            log(f"{len(pending_marks)} video indirilemedi ve başka video işlenemedi: altyapı sorunu sayıldı, "
                "bu videolar turda hemen 'denendi' işaretlenmedi (sayaç yalnız aynı yoklamada başka bir video "
                f"indirilebildiyse artar; {DOWNLOAD_FAIL_LIMIT} ayrı yoklamada indirilemezse işaretlenir).")
        if (marked_now or counts_changed) and not DRY_RUN:
            # Videoya özgü kalıcı hataların "bu turda denendi" işaretini ve indirme
            # başarısızlık sayaçlarını kalıcı hale getiriyoruz — yoksa bir sonraki
            # çalıştırmada aynı video yine tek aday olarak kalıp turu tıkamaya
            # devam eder. Kayıt başarısız olursa (altyapı) çalıştırma düşmesin.
            try:
                save_state(state)
            except requests.RequestException as exc:
                log(f"UYARI: durum kaydedilemedi ({exc}); sayaçlar bir sonraki başarılı kayıtta yazılır.")
        if sel is not None and sel["is_daily_top"] and not force_normal:
            # Çok izlenen havuzunun TÜM adayları başarısız oldu: gün boş geçmesin,
            # AYNI yoklamada normal (300 bin altı rastgele) paylaşıma düş. Günün
            # çok izleneni beklemede kalır (sonraki yoklamalarda ya da "sığmıyorsa
            # şimdi" kuralıyla yeniden denenir).
            log("Çok izlenen havuzunun hiçbir adayı işlenemedi; bu yoklamada normal (rastgele) paylaşıma düşülüyor, "
                "günün çok izleneni beklemede.")
            return _post_one(state, videos_all, posted_ids, daily, already_posted_originals,
                             force_normal=True, _ctx=ctx)
        return False

    # Bu yoklamada sonradan bir video başarıyla işlendi → altyapı sağlam; daha
    # önce indirilemeyenler videoya özgü sayılır ve işaretlenir.
    for pv in pending_marks:
        _mark_attempted(pv)

    log(f"Seçilen video: {candidate['id']} ({candidate.get('permalink')})")
    if sel is not None:
        views = candidate.get("view_count") or 0
        if sel["kind"] == "top":
            left = len(ordered) - ordered.index(candidate) - 1
            log(f"Çok izlenen turu #{sel['cycle']}: video {candidate['id']} (izlenme {views}), turda kalan {left}")
        else:
            log(f"Rastgele ({TOP_MIN_VIEWS} altı): video {candidate['id']} (izlenme {views})")

    # CAPTION_SUFFIX ayarlıysa paylaşımın tam metni olarak kullanılır (orijinal
    # caption'ın yerine geçer); ayarlı değilse orijinal caption aynen kullanılır.
    caption = CAPTION_SUFFIX or (candidate.get("caption") or "").strip()

    if DRY_RUN:
        log("DENEME MODU: Instagram'a paylaşılmadı. Videoyu şu linkten izleyebilirsin:")
        log(public_url)
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            with open(summary_path, "a", encoding="utf-8") as f:
                f.write(
                    "## 🎬 Deneme modu — işlenmiş video\n\n"
                    f"[Videoyu izle]({public_url})\n\n"
                    f"Video 24 saatten eskiyince bir sonraki çalıştırmada otomatik silinir. Beğendiysen "
                    "\"Run workflow\" ile bu sefer **Deneme modu**'nu kapatıp gerçek "
                    "paylaşımı tetikleyebilirsin.\n"
                )
        return True

    try:
        try:
            creation_id = create_media_container(public_url, caption, trial=TRIAL_REEL)
            log(f"Container oluşturuldu: {creation_id}")
            wait_until_ready(creation_id)
            media_id = publish_media(creation_id)
            log(f"Yayınlandı! Yeni medya ID: {media_id}")
        except (requests.HTTPError, RuntimeError, TimeoutError) as exc:
            # Instagram'ın kendi günlük gerçek paylaşım limiti (25'ten önce
            # de gelebiliyor, ör. "Application request limit reached")
            # doldurduğunda çalıştırmayı hatayla çökertmek yerine bu
            # batch'i temiz şekilde burada durduruyoruz.
            log(f"UYARI: Instagram paylaşımı reddetti ({exc}), bu batch sonlandırılıyor.")
            return False
    finally:
        delete_video(remote_name)
        log("Geçici video Supabase'ten silindi.")

    entry = state.get(candidate["id"], {"repost_count": 0})
    entry["repost_count"] = entry.get("repost_count", 0) + 1
    entry["last_reposted_at"] = int(time.time())
    if chosen_edit_params:
        entry["last_edit_params"] = chosen_edit_params
    if sel is not None:
        entry[sel["used_key"]] = sel["cycle"]
        if sel["is_daily_top"]:
            daily["top_done"] = True
    elif MEDIA_SELECTION == "top_viewed_cycle":
        entry["last_cycle_used"] = cycle
    state[candidate["id"]] = entry
    daily["count"] += 1
    daily["last_post_at"] = int(time.time())
    state["_daily"] = daily
    posted_ids.add(media_id)
    state["_posted_ids"] = list(posted_ids)
    already_posted_originals.add(candidate["id"])
    save_state(state)
    return True


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - GitHub Actions'ta hatayı görünür kılmak için
        log(f"HATA: {exc}")
        sys.exit(1)
