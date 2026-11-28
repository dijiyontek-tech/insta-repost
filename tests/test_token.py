"""Instagram anahtarı otomatik yenileme testleri.

Hiçbir gerçek ağ çağrısı yok: `requests` modülü, Supabase Storage ve Instagram
refresh ucunu taklit eden bellek içi bir sahteyle değiştiriliyor. Tüm anahtar
değerleri uydurma ("TEST_TOKEN_*")."""
import hashlib
import importlib.util
import json
import re
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

os.environ.setdefault("IG_BUSINESS_ACCOUNT_ID", "123")
os.environ.setdefault("IG_ACCESS_TOKEN", "TEST_TOKEN_SECRET")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.test")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "TEST_SERVICE_KEY")

_SPEC = importlib.util.spec_from_file_location(
    "repost_under_test", Path(__file__).resolve().parent.parent / "scripts" / "repost.py"
)
repost = importlib.util.module_from_spec(_SPEC)
sys.modules["repost_under_test"] = repost
_SPEC.loader.exec_module(repost)

SECRET = "TEST_TOKEN_SECRET"
FP = hashlib.sha256(SECRET.encode()).hexdigest()[:16]
NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
PRIV = repost.SUPABASE_PRIVATE_BUCKET
TOKEN_URL = f"{repost.SUPABASE_URL}/storage/v1/object/{PRIV}/{repost.TOKEN_PATH}"
BUCKET_URL = f"{repost.SUPABASE_URL}/storage/v1/bucket/{PRIV}"
CREATE_URL = f"{repost.SUPABASE_URL}/storage/v1/bucket"


class Resp:
    def __init__(self, status=200, body=None, text=None):
        self.status_code = status
        self._body = body
        self.text = text if text is not None else json.dumps(body if body is not None else {})

    @property
    def ok(self):
        return self.status_code < 400

    def json(self):
        return self._body

    def raise_for_status(self):
        if not self.ok:
            raise repost.requests.HTTPError(f"{self.status_code} Error for url: x?access_token=LEAK_ME&a=1")


class FakeNet:
    """Supabase özel kovası + Instagram refresh ucu için bellek içi sahte."""

    def __init__(self):
        self.bucket = None  # None=yok, "private", "public"
        self.file = None  # saklanan anahtar kaydı (dict)
        self.refresh_result = ("TEST_TOKEN_NEW", 5184000)  # ya da Exception
        self.calls = []
        self.writes = []  # (url, gövde) — yazılan her şey

    def get(self, url, **kw):
        self.calls.append(("GET", url))
        if url == BUCKET_URL:
            if self.bucket is None:
                return Resp(400, {"message": "Bucket not found"})
            return Resp(200, {"id": PRIV, "public": self.bucket == "public"})
        if url == TOKEN_URL:
            return Resp(200, self.file) if self.file is not None else Resp(400, {"error": "not_found"})
        if url == repost.IG_REFRESH_URL:
            assert kw["params"]["grant_type"] == "ig_refresh_token"
            if isinstance(self.refresh_result, Exception):
                raise self.refresh_result
            tok, exp = self.refresh_result
            if tok is None:
                return Resp(400, {"error": {"message": "Session has expired", "code": 190}})
            return Resp(200, {"access_token": tok, "token_type": "bearer", "expires_in": exp})
        raise AssertionError(f"beklenmeyen GET {url}")

    def post(self, url, **kw):
        self.calls.append(("POST", url))
        if url == CREATE_URL:
            body = json.loads(kw["data"])
            self.writes.append((url, body))
            assert body["public"] is False
            self.bucket = "private"
            return Resp(200, {"name": PRIV})
        raise AssertionError(f"beklenmeyen POST {url}")

    def put(self, url, **kw):
        self.calls.append(("PUT", url))
        body = json.loads(kw["data"])
        self.writes.append((url, body))
        assert url == TOKEN_URL, "anahtar yalnızca özel kovadaki token dosyasına yazılabilir"
        self.file = body
        return Resp(200, {})

    def refresh_calls(self):
        return [c for c in self.calls if c[1] == repost.IG_REFRESH_URL]


@pytest.fixture
def net(monkeypatch, capsys):
    n = FakeNet()
    monkeypatch.setattr(repost.requests, "get", n.get)
    monkeypatch.setattr(repost.requests, "post", n.post)
    monkeypatch.setattr(repost.requests, "put", n.put)
    monkeypatch.setattr(repost, "_active_token", None)
    monkeypatch.setattr(repost, "_known_secrets", set())
    return n


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def stored(token="TEST_TOKEN_STORED", age_days=1, fp=FP, left_days=59):
    return {
        "access_token": token,
        "refreshed_at": iso(NOW - timedelta(days=age_days)),
        "expires_at": iso(NOW + timedelta(days=left_days)),
        "secret_fingerprint": fp,
    }


def test_dosya_yok_sir_kullanilir_ve_yenileme_denenir(net):
    net.bucket = "private"
    tok = repost.ensure_fresh_token(NOW)
    assert len(net.refresh_calls()) == 1
    assert tok == "TEST_TOKEN_NEW" == repost.get_access_token()
    assert net.file["access_token"] == "TEST_TOKEN_NEW"
    assert net.file["secret_fingerprint"] == FP
    assert net.file["refreshed_at"] == iso(NOW)
    assert net.file["expires_at"] == iso(NOW + timedelta(seconds=5184000))


def test_kova_yoksa_ozel_olusturulur(net):
    assert net.bucket is None
    repost.ensure_fresh_token(NOW)
    assert net.bucket == "private"
    assert (CREATE_URL, {"id": PRIV, "name": PRIV, "public": False}) in net.writes


def test_parmak_izi_ayni_ve_taze_saklanan_kullanilir_yenileme_yok(net):
    net.bucket = "private"
    net.file = stored(age_days=1)
    tok = repost.ensure_fresh_token(NOW)
    assert tok == "TEST_TOKEN_STORED" == repost.get_access_token()
    assert net.refresh_calls() == []
    assert not [w for w in net.writes if w[0] == TOKEN_URL]


def test_parmak_izi_ayni_ve_3_gunden_eski_yenilenir_ve_yazilir(net):
    net.bucket = "private"
    net.file = stored(age_days=4)
    tok = repost.ensure_fresh_token(NOW)
    assert len(net.refresh_calls()) == 1
    assert tok == "TEST_TOKEN_NEW"
    assert net.file["access_token"] == "TEST_TOKEN_NEW"
    assert net.file["refreshed_at"] == iso(NOW)


def test_yenileme_saklanan_anahtarla_yapilir_sirla_degil(net, monkeypatch):
    net.bucket = "private"
    net.file = stored(token="TEST_TOKEN_STORED", age_days=4)
    seen = []
    orig = net.get

    def spy(url, **kw):
        if url == repost.IG_REFRESH_URL:
            seen.append(kw["params"]["access_token"])
        return orig(url, **kw)

    monkeypatch.setattr(repost.requests, "get", spy)
    repost.ensure_fresh_token(NOW)
    assert seen == ["TEST_TOKEN_STORED"]


def test_parmak_izi_farkli_sir_kullanilir_dosya_sifirlanir(net):
    net.bucket = "private"
    net.file = stored(token="TEST_TOKEN_OLD", age_days=1, fp="0000000000000000")
    net.refresh_result = (None, 0)  # yenileme de başarısız (taze anahtar <24 saat)
    tok = repost.ensure_fresh_token(NOW)
    assert tok == SECRET == repost.get_access_token()
    assert net.file["access_token"] == SECRET
    assert net.file["secret_fingerprint"] == FP
    assert net.file["refreshed_at"] is None  # bir sonraki çalıştırmada yeniden denenir


def test_parmak_izi_farkli_ve_yenileme_basarili(net):
    net.bucket = "private"
    net.file = stored(token="TEST_TOKEN_OLD", age_days=1, fp="0000000000000000")
    tok = repost.ensure_fresh_token(NOW)
    assert tok == "TEST_TOKEN_NEW"
    assert net.file["secret_fingerprint"] == FP
    assert net.file["access_token"] == "TEST_TOKEN_NEW"


@pytest.mark.parametrize("failure", [(None, 0), RuntimeError("ag hatasi")])
def test_yenileme_hatasi_dusurmez_eski_anahtarla_devam(net, failure):
    net.bucket = "private"
    net.file = stored(age_days=5)
    before = dict(net.file)
    net.refresh_result = failure
    tok = repost.ensure_fresh_token(NOW)  # istisna fırlatmamalı
    assert tok == "TEST_TOKEN_STORED" == repost.get_access_token()
    assert net.file == before


def test_kova_aciksa_anahtar_yazilmaz_ve_okunmaz(net):
    net.bucket = "public"
    net.file = stored(token="TEST_TOKEN_STORED", age_days=9)
    tok = repost.ensure_fresh_token(NOW)
    assert tok == SECRET
    assert net.writes == []
    assert net.refresh_calls() == []
    assert ("GET", TOKEN_URL) not in net.calls
    # herkese açık kovaya (SUPABASE_BUCKET) hiçbir istek gitmemeli
    assert not [c for c in net.calls if f"/{repost.SUPABASE_BUCKET}/" in c[1] and PRIV not in c[1]]


def test_add_mask_satiri_basilir(net, capsys):
    net.bucket = "private"
    net.file = stored(token="TEST_TOKEN_STORED", age_days=4)
    repost.ensure_fresh_token(NOW)
    out = capsys.readouterr().out
    assert "::add-mask::TEST_TOKEN_STORED" in out  # diskten gelen, kullanılmadan önce
    assert "::add-mask::TEST_TOKEN_NEW" in out  # yeni gelen
    assert "::add-mask::TEST_TOKEN_SECRET" in out
    # maskeler, anahtarların kullanıldığı/yazıldığı satırlardan ÖNCE basılmış olmalı
    assert out.index("::add-mask::TEST_TOKEN_NEW") < out.index("yenilendi")


def test_erken_uyari_yenileme_basarisiz_ve_10_gunden_az_kaldi(net, capsys):
    net.bucket = "private"
    net.file = stored(age_days=50, left_days=7)
    net.refresh_result = (None, 0)
    repost.ensure_fresh_token(NOW)
    out = capsys.readouterr().out
    assert "::warning::Instagram anahtarı 7 gün içinde dolacak, yenilenemedi" in out


def test_uyari_yok_yenileme_basarili(net, capsys):
    net.bucket = "private"
    net.file = stored(age_days=50, left_days=7)
    repost.ensure_fresh_token(NOW)
    assert "::warning::" not in capsys.readouterr().out


def test_bozuk_dosya_anahtari_kullanilmaz(net):
    net.bucket = "private"
    net.file = stored(token="BOZUK\n::add-mask::x", age_days=1)
    net.refresh_result = (None, 0)
    tok = repost.ensure_fresh_token(NOW)
    assert tok == SECRET


def test_supabase_hatasi_sirla_devam(net, monkeypatch):
    def boom(url, **kw):
        raise OSError("baglanti yok")

    monkeypatch.setattr(repost.requests, "get", boom)
    assert repost.ensure_fresh_token(NOW) == SECRET


# ---- süzgeç ve tek anahtar kaynağı ----

def test_redact_url_ve_json_ve_bilinen_anahtar(net):
    repost.mask("TEST_TOKEN_NEW")
    text = (
        "400 for url: https://graph.instagram.com/v27.0/1/media?fields=id&access_token=ABC123xyz&limit=5 "
        '{"access_token": "JSONTOKEN"} dÜz TEST_TOKEN_NEW'
    )
    out = repost.redact_secrets(text)
    assert "ABC123xyz" not in out and "JSONTOKEN" not in out and "TEST_TOKEN_NEW" not in out
    assert "access_token=***&limit=5" in out


def test_raise_for_status_verbose_url_sizdirmaz(net, capsys):
    r = Resp(400, {"error": {"message": "Session has expired"}})
    with pytest.raises(repost.requests.HTTPError) as ei:
        repost.raise_for_status_verbose(r)
    assert "LEAK_ME" not in str(ei.value)
    assert ei.value.__cause__ is None and ei.value.__suppress_context__
    assert "LEAK_ME" not in capsys.readouterr().out


def test_log_anahtari_yazmaz(net, capsys):
    repost.mask("TEST_TOKEN_NEW")
    repost.log("anahtar TEST_TOKEN_NEW ile ?access_token=ZZZ")
    out = capsys.readouterr().out
    assert "TEST_TOKEN_NEW" not in out.replace("::add-mask::TEST_TOKEN_NEW", "")
    assert "ZZZ" not in out


def test_tum_graph_cagrilari_get_access_token_kullanir(net, monkeypatch):
    monkeypatch.setattr(repost, "_active_token", "TEST_TOKEN_ACTIVE")
    seen = []

    def get(url, params=None, **kw):
        seen.append((params or {}).get("access_token"))
        return Resp(200, {"data": [], "status_code": "FINISHED"})

    def post(url, data=None, **kw):
        seen.append((data or {}).get("access_token"))
        return Resp(200, {"id": "1"})

    monkeypatch.setattr(repost.requests, "get", get)
    monkeypatch.setattr(repost.requests, "post", post)
    repost.fetch_own_videos()
    repost.fetch_view_count("9")
    repost.create_media_container("http://v", "c", trial=True)
    repost.wait_until_ready("1")
    repost.publish_media("1")
    assert seen == ["TEST_TOKEN_ACTIVE"] * 5


def test_gate_modu_instagram_ve_ozel_kovaya_gitmez(net, monkeypatch):
    """GATE_ONLY=true: ensure_fresh_token hiç çağrılmaz, Instagram/özel kova çağrısı yok."""
    monkeypatch.setenv("GATE_ONLY", "true")
    monkeypatch.setenv("POSTS_PER_RUN", "1")  # _gate() kilitsiz erken döner
    monkeypatch.setattr(repost, "ensure_fresh_token", lambda *a, **k: pytest.fail("gate'te yenileme çağrıldı"))
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    repost.main()
    assert net.calls == []


def test_main_yenileme_hatasi_isi_dusurmez(net, monkeypatch):
    monkeypatch.delenv("GATE_ONLY", raising=False)
    monkeypatch.setenv("POSTS_PER_RUN", "1")
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    order = []
    monkeypatch.setattr(repost, "acquire_lock", lambda timeout_s=0: order.append("lock") or True)
    monkeypatch.setattr(repost, "release_lock", lambda: order.append("release"))
    monkeypatch.setattr(repost, "_run", lambda: order.append("run"))

    def bad():
        order.append("refresh")
        raise RuntimeError("beklenmedik")

    monkeypatch.setattr(repost, "ensure_fresh_token", bad)
    repost.main()
    assert order == ["lock", "refresh", "run", "release"]


# ---- Graph API sürümü: tek sabit, eski (süresi dolacak) sürüme dönüş yok ----

def test_graph_surumu_tek_sabitten_ve_eski_degil():
    m = re.fullmatch(r"v(\d+)\.0", repost.GRAPH_API_VERSION)
    assert m, repost.GRAPH_API_VERSION
    # Eski sürümler Meta tarafından kaldırılıyor (21.01.2027, 20.05.2027 ...). En az v23.0 (üretimde v27.0).
    assert int(m.group(1)) >= 23
    assert repost.GRAPH_BASE.endswith("/" + repost.GRAPH_API_VERSION)
    assert repost.GRAPH_BASE_FACEBOOK.endswith("/" + repost.GRAPH_API_VERSION)


# ---- anahtar türüne göre taban adres ve yenileme (EAA = süresiz sistem kullanıcısı) ----

def test_eaa_anahtar_facebook_tabani_ve_yenileme_yok(net, monkeypatch):
    monkeypatch.setattr(repost, "IG_SECRET_TOKEN", "EAATEST_SYSTEM_USER")
    tok = repost.ensure_fresh_token(NOW)
    assert tok == "EAATEST_SYSTEM_USER" == repost.get_access_token()
    assert repost.get_graph_base() == f"https://graph.facebook.com/{repost.GRAPH_API_VERSION}"
    # ne yenileme, ne özel kova, ne Supabase: hiç ağ çağrısı yok, hiçbir şey yazılmadı
    assert net.calls == [] and net.writes == []


def test_eaa_log_mesaji_ve_mask(net, capsys, monkeypatch):
    monkeypatch.setattr(repost, "IG_SECRET_TOKEN", "EAATEST_SYSTEM_USER")
    repost.ensure_fresh_token(NOW)
    out = capsys.readouterr().out
    assert "süresiz sistem kullanıcısı anahtarı, yenileme gerekmiyor" in out.lower()
    assert "::add-mask::EAATEST_SYSTEM_USER" in out


def test_eaa_tum_graph_cagrilari_facebook_tabanini_kullanir(net, monkeypatch):
    monkeypatch.setattr(repost, "IG_SECRET_TOKEN", "EAATEST_SYSTEM_USER")
    repost.ensure_fresh_token(NOW)
    urls = []

    def get(url, params=None, **kw):
        urls.append(url)
        return Resp(200, {"data": [], "status_code": "FINISHED"})

    def post(url, data=None, **kw):
        urls.append(url)
        return Resp(200, {"id": "1"})

    monkeypatch.setattr(repost.requests, "get", get)
    monkeypatch.setattr(repost.requests, "post", post)
    repost.fetch_own_videos()
    repost.fetch_view_count("9")
    repost.create_media_container("http://v", "c", trial=True)
    repost.wait_until_ready("1")
    repost.publish_media("1")
    assert len(urls) == 5
    assert all(u.startswith(f"https://graph.facebook.com/{repost.GRAPH_API_VERSION}/") for u in urls), urls


def test_igaa_anahtar_instagram_tabani_ve_mevcut_yenileme(net, monkeypatch):
    monkeypatch.setattr(repost, "IG_SECRET_TOKEN", "IGAATEST_LOGIN")
    net.bucket = "private"
    tok = repost.ensure_fresh_token(NOW)
    assert len(net.refresh_calls()) == 1
    assert tok == "TEST_TOKEN_NEW"  # yenilenmiş anahtar da IG tabanında kalır
    assert repost.get_graph_base() == f"https://graph.instagram.com/{repost.GRAPH_API_VERSION}"
    assert net.file["secret_fingerprint"] == hashlib.sha256(b"IGAATEST_LOGIN").hexdigest()[:16]


def test_igaa_graph_cagrilari_instagram_tabanini_kullanir(net, monkeypatch):
    monkeypatch.setattr(repost, "_active_token", "IGAATEST_LOGIN")
    urls = []
    monkeypatch.setattr(repost.requests, "get", lambda url, **kw: urls.append(url) or Resp(200, {"data": []}))
    repost.fetch_own_videos()
    repost.fetch_view_count("9")
    assert urls and all(u.startswith(f"https://graph.instagram.com/{repost.GRAPH_API_VERSION}/") for u in urls)


# ---- güvenlik denetimi sertleştirmeleri D1-D3 ----

def test_d1_sondaki_satir_sonu_kabul_edilmez(net):
    """D1: `$` sondaki "\\n"yi kabul ediyordu; tam eşleşme gerekir."""
    net.bucket = "private"
    net.file = stored(token="TEST_TOKEN_STORED\n", age_days=1)
    net.refresh_result = (None, 0)
    assert repost.ensure_fresh_token(NOW) == SECRET  # saklanan (sonu \n) reddedilir


def test_d1_yeni_anahtar_sonunda_satir_sonu_reddedilir(net):
    net.bucket = "private"
    net.refresh_result = ("TEST_TOKEN_NEW\n", 5184000)
    tok = repost.ensure_fresh_token(NOW)  # yenileme geçersiz yanıt -> sırla devam
    assert tok == SECRET
    assert "TEST_TOKEN_NEW" not in json.dumps(net.file)


@pytest.mark.parametrize("body", [{}, {"id": PRIV}, {"public": None}, {"public": "false"}, {"public": 0}, {"public": True}])
def test_d2_public_alani_belirsizse_kova_acik_sayilir(net, monkeypatch, body):
    net.bucket = "private"
    net.file = stored(age_days=9)
    orig = net.get
    monkeypatch.setattr(
        repost.requests, "get",
        lambda url, **kw: Resp(200, body) if url == BUCKET_URL else orig(url, **kw),
    )
    tok = repost.ensure_fresh_token(NOW)
    assert tok == SECRET
    assert net.writes == [] and net.refresh_calls() == []


def test_d2_yalniz_public_false_ozel_sayilir(net, monkeypatch):
    net.bucket = "private"  # FakeNet {"public": False} döner
    assert repost.ensure_private_bucket() is True


def test_d3_govde_once_suzulur_sonra_kesilir(net, capsys):
    """D3: bilinen anahtar 2000. karakterde ikiye bölünse bile ön eki sızmamalı
    (önce kesip sonra süzmek "TEST_TOKE" gibi bir parçayı açıkta bırakıyordu)."""
    repost.mask("TEST_TOKEN_LONGSECRET")
    r = Resp(400, text="x" * 1990 + "TEST_TOKEN_LONGSECRET")
    with pytest.raises(repost.requests.HTTPError):
        repost.raise_for_status_verbose(r)
    out = capsys.readouterr().out.replace("::add-mask::TEST_TOKEN_LONGSECRET", "")
    assert "TEST_TOKE" not in out
    assert "x" * 1990 in out  # gövde yine loglanıyor


def test_d3_kisa_govde_kesilmeden_suzulur(net, capsys):
    r = Resp(400, text='{"access_token": "SHOULDNOTSHOW"}')
    with pytest.raises(repost.requests.HTTPError):
        repost.raise_for_status_verbose(r)
    out = capsys.readouterr().out
    assert "SHOULDNOTSHOW" not in out
