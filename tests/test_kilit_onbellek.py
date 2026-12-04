"""IR-4: Supabase Storage CDN önbelleği kilit/durum okumalarını bozmasın.

Gerçek ağ yok. FakeStorage, yazma/silme sonrası "önbellek atlatılmayan"
okumalara bir süre ESKİ içeriği döndürür (CDN'in eski kopyası, geçersiz kılma
gecikmesi). Zaman sahte bir saatle ilerler (time.sleep/time.time yamalı)."""
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("IG_BUSINESS_ACCOUNT_ID", "123")
os.environ.setdefault("IG_ACCESS_TOKEN", "TEST_TOKEN_SECRET")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.test")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "TEST_SERVICE_KEY")

_ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("repost_kilit_under_test", _ROOT / "scripts" / "repost.py")
repost = importlib.util.module_from_spec(_SPEC)
sys.modules["repost_kilit_under_test"] = repost
_SPEC.loader.exec_module(repost)

BASE = f"{repost.SUPABASE_URL}/storage/v1/object/{repost.SUPABASE_BUCKET}/"
LOCK_URL = BASE + repost.LOCK_PATH
STATE_URL = BASE + repost.STATE_PATH
# (taban kıyasında eski kodda bu sabitler yok; varsayılanlarla yüklenir)
NONCE = getattr(repost, "CACHE_NONCE_PARAM", "cacheNonce")
SELFTEST_URL = BASE + getattr(repost, "LOCK_SELFTEST_PATH", "state/lock-selftest.json")
PRIV_URL = f"{repost.SUPABASE_URL}/storage/v1/object/{repost.SUPABASE_PRIVATE_BUCKET}/{repost.TOKEN_PATH}"

CDN_TTL = 60  # geçersiz kılma gecikmesi (sn); belgede "60 saniyeye kadar"


class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body) if body is not None else ""
        self.headers = headers or {}

    @property
    def ok(self):
        return self.status_code < 400

    def json(self):
        if self._body is None:
            raise ValueError("gövde yok")
        return self._body

    def raise_for_status(self):
        if not self.ok:
            raise repost.requests.HTTPError(f"{self.status_code} Error")


class Clock:
    def __init__(self, t0=1_800_000_000.0):
        self.now = t0
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


class FakeStorage:
    """Bellek içi Supabase Storage + eski içeriği tutan CDN.

    bypass: önbelleği hangi istek özelliği atlatır — "query" (benzersiz sorgu
    parametresi), "header" (Cache-Control: no-cache), "both" ya da "none".
    Atlatılmayan GET'ler, nesne son yazılmadan/silinmeden önceki içeriği
    (CDN'deki eski kopya) CDN_TTL sn boyunca döndürür."""

    def __init__(self, clock, bypass="both"):
        self.clock = clock
        self.bypass = bypass
        self.objs = {}  # url -> bayt gövde (dict)
        self.cdn = {}  # url -> (eski_içerik ya da None, bitiş_zamanı)
        self.reqs = []  # (yöntem, url, headers, params)
        self.read_fail = 0  # ilk N GET 500 dönsün (kilit URL'si için)
        self.on_get = None

    # -- yardımcılar
    def _hit_cdn(self, url, headers, params):
        h = {k.lower(): v for k, v in (headers or {}).items()}
        by_q = bool(params) and NONCE in params
        by_h = "no-cache" in h.get("cache-control", "")
        if self.bypass == "both":
            return not (by_q or by_h)
        if self.bypass == "query":
            return not by_q
        if self.bypass == "header":
            return not by_h
        return True

    def _snapshot(self, url):
        cur = self.cdn.get(url)
        if cur is not None and cur[1] > self.clock.now:
            return  # CDN hâlâ eski kopyayı sunuyor; üstüne yazma
        self.cdn[url] = (self.objs.get(url), self.clock.now + CDN_TTL)

    # -- requests yerine
    def get(self, url, headers=None, params=None, **kw):
        self.reqs.append(("GET", url, headers or {}, params or {}))
        if url == LOCK_URL and self.read_fail > 0:
            self.read_fail -= 1
            return Resp(500, {"error": "boom"})
        if self.on_get:
            self.on_get(url)
        hit = self.cdn.get(url)
        if hit and hit[1] > self.clock.now and self._hit_cdn(url, headers, params):
            old = hit[0]
            return Resp(200, dict(old), {"age": "123", "cf-cache-status": "HIT"}) if old is not None else Resp(404, {"error": "not_found"})
        cur = self.objs.get(url)
        if cur is None:
            return Resp(404, {"error": "not_found"})
        return Resp(200, json.loads(json.dumps(cur)), {"cf-cache-status": "MISS"})

    def post(self, url, headers=None, data=None, **kw):
        self.reqs.append(("POST", url, headers or {}, {}))
        if url in self.objs:
            return Resp(400, {"statusCode": "409", "error": "Duplicate", "code": "KeyAlreadyExists"})
        self._snapshot(url)
        self.objs[url] = json.loads(data)
        return Resp(200, {"Key": url})

    def put(self, url, headers=None, data=None, **kw):
        self.reqs.append(("PUT", url, headers or {}, {}))
        self._snapshot(url)
        self.objs[url] = json.loads(data)
        return Resp(200, {"Key": url})

    def delete(self, url, headers=None, **kw):
        self.reqs.append(("DELETE", url, headers or {}, {}))
        if url not in self.objs:
            return Resp(404, {"error": "not_found"})
        self._snapshot(url)
        del self.objs[url]
        return Resp(200, {"message": "Successfully deleted"})

    def of(self, method, url=None):
        return [r for r in self.reqs if r[0] == method and (url is None or r[1] == url)]


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(repost.time, "time", c.time)
    monkeypatch.setattr(repost.time, "sleep", c.sleep)
    return c


def install(monkeypatch, clock, bypass="both"):
    st = FakeStorage(clock, bypass)
    monkeypatch.setattr(repost.requests, "get", st.get)
    monkeypatch.setattr(repost.requests, "post", st.post)
    monkeypatch.setattr(repost.requests, "put", st.put)
    monkeypatch.setattr(repost.requests, "delete", st.delete)
    monkeypatch.setattr(repost, "_held_lock_token", None, raising=False)
    return st


@pytest.fixture
def store(monkeypatch, clock):
    return install(monkeypatch, clock, "both")


def stale_lock(st, clock, age=700, token="OLD-1"):
    """CDN'in de bildiği (önbelleğe girmiş) bayat bir kilit."""
    st.objs[LOCK_URL] = {"locked_at": clock.now - age, "token": token}
    st.cdn[LOCK_URL] = (dict(st.objs[LOCK_URL]), clock.now + 3600)  # eski okumalar önbellekte


# ---------------- acquire_lock ----------------

@pytest.mark.parametrize("bypass", ["both", "query", "header"])
def test_onbellekte_eski_bayat_kilit_varken_kilit_alinir(monkeypatch, clock, bypass):
    st = install(monkeypatch, clock, bypass)
    stale_lock(st, clock)
    t0 = clock.now
    assert repost.acquire_lock(timeout_s=45) is True
    assert clock.now - t0 < 10  # 45 sn'lik gate bütçesine hiç yaklaşmadan
    assert st.objs[LOCK_URL]["token"] == repost._held_lock_token  # dosyada bizim token


def test_onbellek_atlatilmazsa_eski_kod_gibi_takilir(monkeypatch, clock):
    """Kontrol: sahte CDN gerçekten eski içerik veriyor (testin dişi var)."""
    st = install(monkeypatch, clock, "none")
    stale_lock(st, clock)
    assert repost.acquire_lock(timeout_s=45) is False


def test_dolu_taze_kilitte_false_ve_baskasinin_kilidine_dokunmaz(store, clock):
    store.objs[LOCK_URL] = {"locked_at": clock.now - 30, "token": "BASKA-1"}
    assert repost.acquire_lock(timeout_s=12) is False
    assert store.objs[LOCK_URL]["token"] == "BASKA-1"
    assert store.of("DELETE") == []


def test_dogrulama_okumasi_gecici_hatada_hemen_vazgecmez(store, clock):
    store.read_fail = 2  # ilk iki doğrulama okuması 500, üçüncü tamam
    assert repost.acquire_lock(timeout_s=45) is True
    assert 1 in clock.sleeps  # 1 sn aralıkla yeniden okudu


def test_doğrulanamayan_kendi_kilidi_sonraki_turda_tanir(store, clock):
    store.read_fail = 3  # 3 doğrulama okumasının hepsi 500
    assert repost.acquire_lock(timeout_s=45) is True
    # kendi kilidini silip yeniden oluşturmadı: tek POST başarılı
    assert [r[0] for r in store.reqs if r[0] in ("POST", "DELETE")] == ["POST", "POST"]
    assert store.of("DELETE") == []


def test_sure_dolunca_kendi_yetim_kilidini_siler_okuma_hatasinda(store, clock):
    store.read_fail = 4  # 3 doğrulama + temizlik okuması 500
    assert repost.acquire_lock(timeout_s=1) is False
    assert LOCK_URL not in store.objs


def test_sure_dolunca_kendi_token_i_gorunuyorsa_siler(store, clock):
    store.read_fail = 3  # doğrulamalar 500; temizlik okuması bizim token'ı görür
    assert repost.acquire_lock(timeout_s=1) is False
    assert LOCK_URL not in store.objs


def test_sure_dolunca_baskasinin_kilidini_silmez(store, clock):
    def swap(url):
        # doğrulama okumaları sırasında kilidi başkası devralmış
        if url == LOCK_URL and store.objs.get(LOCK_URL, {}).get("token") != "BASKA-9":
            store.objs[LOCK_URL] = {"locked_at": clock.now, "token": "BASKA-9"}

    store.on_get = swap
    assert repost.acquire_lock(timeout_s=1) is False
    assert store.objs[LOCK_URL]["token"] == "BASKA-9"
    assert store.of("DELETE") == []


def test_kilit_teshis_logu_bir_kez(store, clock, capsys):
    store.objs[LOCK_URL] = {"locked_at": clock.now - 30, "token": "BASKA-1"}
    repost.acquire_lock(timeout_s=30)
    out = capsys.readouterr().out
    assert out.count("Kilit teşhis: oluşturma HTTP") == 1


def test_okumalar_onbellek_atlatma_gonderir_yazmalar_cache_control(store, clock):
    stale_lock(store, clock)
    repost.acquire_lock(timeout_s=45)
    gets = store.of("GET", LOCK_URL)
    assert gets
    nonces = [g[3][NONCE] for g in gets]
    assert len(set(nonces)) == len(nonces)  # her okumada benzersiz
    for _m, _u, h, _p in gets:
        assert h["Cache-Control"] == "no-cache" and h["Pragma"] == "no-cache"
    for _m, _u, h, _p in store.of("POST", LOCK_URL):
        assert "max-age=0" in h["Cache-Control"] and "no-cache" in h["Cache-Control"]
        assert h["x-upsert"] == "false"


# ---------------- release_lock ----------------

def test_release_yalniz_bizim_token_iken_siler(store, clock):
    assert repost.acquire_lock(timeout_s=10)
    repost.release_lock()
    assert LOCK_URL not in store.objs


def test_release_baskasi_devralmissa_silmez(store, clock):
    assert repost.acquire_lock(timeout_s=10)
    store.objs[LOCK_URL] = {"locked_at": clock.now, "token": "DEVRALAN-1"}  # biz uzun sürünce devraldı
    repost.release_lock()
    assert store.objs[LOCK_URL]["token"] == "DEVRALAN-1"


def test_release_token_bilinmiyorsa_eski_davranis_siler(store, clock):
    store.objs[LOCK_URL] = {"locked_at": clock.now, "token": "X-1"}
    repost.release_lock()
    assert LOCK_URL not in store.objs


def test_release_okunamazsa_yine_de_siler(store, clock):
    assert repost.acquire_lock(timeout_s=10)
    store.read_fail = 1
    repost.release_lock()
    assert LOCK_URL not in store.objs


# ---------------- load_state / save_state ----------------

@pytest.mark.parametrize("bypass", ["both", "query", "header"])
def test_load_state_onbellekte_eski_olsa_da_guncel_icerigi_alir(monkeypatch, clock, bypass):
    st = install(monkeypatch, clock, bypass)
    repost.save_state({"v": 1})
    assert repost.load_state() == {"v": 1}
    st.cdn[STATE_URL] = ({"v": 1}, clock.now + 3600)  # CDN v1'i tutuyor
    repost.save_state({"v": 2, "_daily": {"count": 3}})
    assert repost.load_state() == {"v": 2, "_daily": {"count": 3}}


def test_load_state_onbellek_atlatilmazsa_eski_gelir(monkeypatch, clock):
    st = install(monkeypatch, clock, "none")
    repost.save_state({"v": 1})
    st.cdn[STATE_URL] = ({"v": 1}, clock.now + 3600)
    repost.save_state({"v": 2})
    assert repost.load_state() == {"v": 1}  # kontrol: fake'in dişi var


def test_save_state_cache_control_sifir(store):
    repost.save_state({"a": 1})
    (_m, _u, h, _p), = store.of("PUT", STATE_URL)
    assert "max-age=0" in h["Cache-Control"] and "no-cache" in h["Cache-Control"]


def test_ozel_kova_anahtar_dosyasi_okuma_ve_yazma(store):
    repost._save_token_file({"token": "TEST_T", "expires_at": "x"})
    (_m, _u, h, _p), = store.of("PUT", PRIV_URL)
    assert "max-age=0" in h["Cache-Control"]
    store.cdn[PRIV_URL] = ({"token": "ESKI"}, 10**12)
    assert repost._load_token_file()["token"] == "TEST_T"
    (_m, _u, h, p), = store.of("GET", PRIV_URL)
    assert h["Cache-Control"] == "no-cache" and NONCE in p


# ---------------- gate ----------------

def test_gate_onbellek_varken_kilidi_alir_state_yazar_ve_birakir(monkeypatch, clock):
    st = install(monkeypatch, clock, "both")
    monkeypatch.setenv("POSTS_PER_RUN", "auto")
    stale_lock(st, clock)
    seen = {}

    def fake_decide(daily):
        seen["daily"] = dict(daily)
        return 0

    monkeypatch.setattr(repost, "_decide_auto_batch_size", fake_decide)
    assert repost._gate() is False  # bu yoklamada paylaşım yok ama kilit alındı/bırakıldı
    assert LOCK_URL not in st.objs
    assert "_daily" in st.objs[STATE_URL]
    # bir sonraki okuma (önbellekli CDN'e rağmen) gate'in yazdığını görür
    st.cdn[STATE_URL] = ({}, clock.now + 3600)
    assert "_daily" in repost.load_state()


def test_gate_kilit_tutuluyorsa_atlar_ve_kilit_durumunu_loglar(monkeypatch, clock, capsys):
    st = install(monkeypatch, clock, "both")
    monkeypatch.setenv("POSTS_PER_RUN", "auto")
    st.objs[LOCK_URL] = {"locked_at": clock.now - 20, "token": "REPOST-1"}
    assert repost._gate() is False
    out = capsys.readouterr().out
    assert "kilit alınamadı" in out
    assert "bayat değil" in out


# ---------------- lock_selftest ----------------

def test_selftest_yalniz_test_dosyasina_dokunur_ve_iki_yontemi_loglar(monkeypatch, clock, capsys):
    st = install(monkeypatch, clock, "both")
    st.objs[LOCK_URL] = {"locked_at": 1.0, "token": "GERCEK-1"}
    st.objs[STATE_URL] = {"_posted_ids": ["1"]}
    assert repost._lock_selftest() is True
    touched = {r[1] for r in st.reqs}
    assert touched == {SELFTEST_URL}
    assert st.objs[LOCK_URL] == {"locked_at": 1.0, "token": "GERCEK-1"}
    assert st.objs[STATE_URL] == {"_posted_ids": ["1"]}
    assert SELFTEST_URL not in st.objs  # test dosyası silindi
    out = capsys.readouterr().out
    assert "okuma=önbelleksiz(yeni)" in out and "okuma=önbellekli(eski)" in out
    assert "cf-cache-status=HIT" in out and "age=123" in out
    assert "sonuç=ESKİ/FARKLI" in out  # eski yöntem CDN'de eski içeriği yakaladı
    assert "ÖZET: önbelleksiz okumalar hep güncel mi? EVET" in out
    assert "eski içerik döndürdü mü? EVET" in out


def test_selftest_onbelleksiz_okuma_bozuksa_ozet_hayir(monkeypatch, clock, capsys):
    install(monkeypatch, clock, "none")  # yeni yöntem de atlatamıyor
    assert repost._lock_selftest() is False
    assert "önbelleksiz okumalar hep güncel mi? HAYIR" in capsys.readouterr().out


def test_selftest_hata_olsa_da_test_dosyasini_siler(monkeypatch, clock):
    st = install(monkeypatch, clock, "both")
    monkeypatch.setattr(repost.requests, "put", lambda *a, **k: (_ for _ in ()).throw(OSError("kesildi")))
    with pytest.raises(OSError):
        repost._lock_selftest()
    assert SELFTEST_URL not in st.objs


def test_main_selftest_paylasim_yapmaz_gate_cikisi_false(monkeypatch, clock, tmp_path):
    st = install(monkeypatch, clock, "both")
    out = tmp_path / "gh_out"
    monkeypatch.setenv("LOCK_SELFTEST", "true")
    monkeypatch.setenv("GATE_ONLY", "true")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(repost, "_run", lambda: pytest.fail("paylaşım akışı çalıştı"))
    monkeypatch.setattr(repost, "acquire_lock", lambda **k: pytest.fail("gerçek kilit alındı"))
    repost.main()
    assert out.read_text() == "post=false\n"
    assert {r[1] for r in st.reqs} == {SELFTEST_URL}
