"""Günlük paylaşım kuralı (IR-3) testleri: günde 1 çok izlenen (>= TOP_MIN_VIEWS,
azalan sırayla tur) + 4-6 rastgele (eşiğin altı).

Hiçbir gerçek ağ çağrısı yok: indirme/işleme/yükleme/Instagram/state kayıt
fonksiyonları sahtelerle değiştirilir. Tüm kimlikler uydurma."""
import copy
import importlib.util
import os
import random
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

os.environ.setdefault("IG_BUSINESS_ACCOUNT_ID", "123")
os.environ.setdefault("IG_ACCESS_TOKEN", "TEST_TOKEN_SECRET")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.test")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "TEST_SERVICE_KEY")

_ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("repost_gunluk_under_test", _ROOT / "scripts" / "repost.py")
repost = importlib.util.module_from_spec(_SPEC)
sys.modules["repost_gunluk_under_test"] = repost
_SPEC.loader.exec_module(repost)

_REAL_GET_VIEW_COUNTS = repost.get_view_counts
TZ = ZoneInfo("Europe/Istanbul")
THR = 300_000


def _day(h=10, m=0):
    return datetime(2026, 12, 1, h, m, 0, tzinfo=TZ)


def make_videos(n_top=5, n_low=12):
    """T1 en yüksek ... Tn_top; L1..Ln_low eşiğin altında."""
    vids = []
    for i in range(n_top):
        vids.append({"id": f"T{i+1}", "views": 3_000_000 - i * 200_000, "caption": "x", "permalink": f"p/T{i+1}"})
    for i in range(n_low):
        vids.append({"id": f"L{i+1}", "views": 250_000 - i * 15_000, "caption": "x", "permalink": f"p/L{i+1}"})
    return vids


@pytest.fixture
def env(monkeypatch):
    """_post_one'ı ağsız çalıştırmak için ortak sahteler; kayıtlar ns'de."""
    ns = type("NS", (), {})()
    ns.saves = []
    ns.published = []
    monkeypatch.setattr(repost, "MEDIA_SELECTION", repost.DAILY_TOP_MODE)
    monkeypatch.setattr(repost, "TOP_MIN_VIEWS", THR)
    monkeypatch.setattr(repost, "DRY_RUN", False)
    monkeypatch.setattr(repost, "TRIAL_REEL", True)
    monkeypatch.setattr(repost, "CAPTION_SUFFIX", "")
    monkeypatch.setattr(repost, "fetch_video_bytes_cached", lambda v: b"x")
    monkeypatch.setattr(repost, "process_video", lambda src, dst, last: {"p": 1})
    monkeypatch.setattr(repost, "upload_video", lambda dst, name: "https://u.test/v.mp4")
    monkeypatch.setattr(repost, "delete_video", lambda name: None)
    monkeypatch.setattr(repost, "create_media_container", lambda url, cap, trial=False: "c1")
    monkeypatch.setattr(repost, "wait_until_ready", lambda cid: None)

    def fake_publish(cid):
        mid = f"M{len(ns.published) + 1}"
        ns.published.append(mid)
        return mid

    monkeypatch.setattr(repost, "publish_media", fake_publish)
    monkeypatch.setattr(repost, "save_state", lambda st: ns.saves.append(copy.deepcopy(st)))
    ns.videos = make_videos()

    def fake_views(state, vids):
        return {v["id"]: v["views"] for v in ns.videos}

    monkeypatch.setattr(repost, "get_view_counts", fake_views)
    ns.mp = monkeypatch
    return ns


def post(ns, state, daily, already=None):
    """Bir paylaşım yapar; (başarı, seçilen orijinal video id) döner."""
    posted_ids = set(state.get("_posted_ids", []))
    already = already if already is not None else set()
    before = set(already)
    vids = [dict(v) for v in ns.videos]
    ok = repost._post_one(state, vids, posted_ids, daily, already)
    chosen = (already - before) or {None}
    return ok, next(iter(chosen))


def new_daily(count=0, **extra):
    d = {"date": "2026-12-01", "count": count}
    d.update(extra)
    return d


# ---------- 1. Slot planlayıcı ----------

@pytest.mark.parametrize("target", [5, 6, 7])
def test_planlayici_her_zaman_gecerli(monkeypatch, target):
    monkeypatch.setattr(repost, "_tr_now", lambda: _day())
    gap = repost._min_gap_minutes(target) * 60
    start = int(_day(9, 0).timestamp())
    end = int(_day(20, 40).timestamp())
    ok = 0
    prev = None
    random.seed(1234 + target)
    for _ in range(10_000):
        slots = repost._plan_daily_slots(target, prev)
        assert len(slots) == target
        assert slots == sorted(slots)
        assert all(start <= t <= end for t in slots)
        assert all(b - a >= gap for a, b in zip(slots, slots[1:]))
        ok += 1
        prev = slots  # ardışık günler zinciri: dünün saatleri de devrede
    assert ok == 10_000


def test_planlayici_yedi_slot_aralik_100():
    assert repost._min_gap_minutes(7) == 100
    assert repost._min_gap_minutes(5) == 100
    assert repost._min_gap_minutes(4) == 100


def test_planlayici_dunun_saatlerinden_kacinir(monkeypatch):
    monkeypatch.setattr(repost, "_tr_now", lambda: _day())
    prev = [int(_day(h, m).timestamp()) for h, m in [(9, 30), (12, 0), (15, 0), (18, 0)]]
    prev_min = [repost._minute_of_day(t) for t in prev]
    random.seed(7)
    for _ in range(300):
        slots = repost._plan_daily_slots(5, prev)
        for t in slots:
            assert all(abs(repost._minute_of_day(t) - pm) >= repost.AVOID_PREV_DAY_MINUTES for pm in prev_min)


def test_planlayici_dunu_sigmazsa_gevsetir_ve_logla(monkeypatch, capsys):
    """Dünün saatleri ±25 dk ile her yeri kapatırsa plan yine de geçerli
    çıkmalı ve gevşetme/vazgeçme loglanmalı."""
    monkeypatch.setattr(repost, "_tr_now", lambda: _day())
    prev = [int(_day(9, 0).timestamp()) + i * 3000 for i in range(14)]  # 50 dk arayla: ±25 dk her yeri kapatır
    random.seed(3)
    slots = repost._plan_daily_slots(7, prev)
    gap = repost._min_gap_minutes(7) * 60
    assert all(b - a >= gap for a, b in zip(slots, slots[1:]))
    assert slots[-1] <= int(_day(20, 40).timestamp())
    out = capsys.readouterr().out
    assert "Not:" in out  # ya gevşetildi ya da kaçınma uygulanamadı, bir şekilde loglandı


def test_gun_simulasyonu_yedi_paylasim_21e_kadar_biter(monkeypatch):
    """15 dk'lık yoklama + en çok 4 dk bekleme ile 7 paylaşımlı gün: hepsi
    paylaşılır, art arda gerçek paylaşımlar >= 80 dk (100 dk plan − 20 dk
    yoklama payı), sonuncusu 21:00'dan önce."""
    random.seed(99)
    monkeypatch.setattr(repost, "MEDIA_SELECTION", repost.DAILY_TOP_MODE)
    monkeypatch.setattr(repost, "DAILY_PUBLISH_LIMIT", 7)
    clock = {"t": 0.0}
    monkeypatch.setattr(repost.time, "time", lambda: clock["t"])
    monkeypatch.setattr(repost, "_tr_now", lambda: datetime.fromtimestamp(clock["t"], TZ))
    worst_last = 0
    for day in range(300):
        d0 = datetime(2026, 12, 1, 0, 0, tzinfo=TZ).timestamp()
        daily = {"date": "x", "count": 0, "prev_slots": []}
        # hedefi 7'ye zorla (en zor durum): random.randint(4,6)+1 = 7 için 6 seç
        monkeypatch.setattr(repost.random, "randint", lambda a, b, _r=random.Random(day).randint: _r(a, b) if (a, b) != (4, 6) else 6)
        posts = []
        poll = d0 + 8 * 3600 + 3 * 60
        while poll < d0 + 21.5 * 3600:
            clock["t"] = poll
            if repost._decide_auto_batch_size(daily) > 0:
                post_t = poll + random.uniform(0, 240)
                clock["t"] = post_t
                posts.append(post_t)
                daily["count"] += 1
                daily["last_post_at"] = int(post_t)
            poll += 15 * 60
        assert daily["target"] == 7
        assert len(posts) == 7, f"gün {day}: {len(posts)} paylaşım"
        assert all(b - a >= repost._runtime_min_gap_seconds(7) for a, b in zip(posts, posts[1:]))
        assert repost._runtime_min_gap_seconds(7) == 80 * 60
        worst_last = max(worst_last, posts[-1] - d0)
        assert posts[-1] <= d0 + 21 * 3600, "son paylaşım 21:00'u geçti"
    # (sonuç testin çıktısında görünsün diye)
    print("en geç son paylaşım:", worst_last / 3600)


def test_biriken_slotlar_seri_paylasilmaz(monkeypatch):
    """Yoklamalar saatlerce atlanıp birden çok slot birikse bile paylaşımlar
    çalışma anı aralığıyla (>= 80 dk) ayrılır."""
    monkeypatch.setattr(repost, "MEDIA_SELECTION", repost.DAILY_TOP_MODE)
    clock = {"t": _day(9, 0).timestamp()}
    monkeypatch.setattr(repost.time, "time", lambda: clock["t"])
    monkeypatch.setattr(repost, "_tr_now", lambda: datetime.fromtimestamp(clock["t"], TZ))
    base = _day(9, 0).timestamp()
    daily = {"date": "x", "count": 0, "target": 6, "top_slot_index": 0,
             "slots": [int(base + i * 100 * 60) for i in range(6)]}
    clock["t"] = _day(16, 0).timestamp()  # ilk 5 slot birikmiş
    posts = []
    while clock["t"] < _day(20, 50).timestamp():
        if repost._decide_auto_batch_size(daily) > 0:
            posts.append(clock["t"])
            daily["count"] += 1
            daily["last_post_at"] = int(clock["t"])
        clock["t"] += 15 * 60
    assert len(posts) >= 3
    assert all(b - a >= 80 * 60 for a, b in zip(posts, posts[1:]))


# ---------- 2. Gün planı ----------

def test_yeni_modda_plan_5_ile_7_ve_top_slot(monkeypatch):
    monkeypatch.setattr(repost, "MEDIA_SELECTION", repost.DAILY_TOP_MODE)
    monkeypatch.setattr(repost, "DAILY_PUBLISH_LIMIT", 7)
    monkeypatch.setattr(repost, "_tr_now", lambda: _day())
    targets, idxs = set(), set()
    for _ in range(400):
        d = {"date": "x", "count": 0}
        repost._decide_auto_batch_size(d)
        targets.add(d["target"])
        idxs.add(d["top_slot_index"])
        assert 0 <= d["top_slot_index"] < d["target"]
        assert d["top_done"] is False
        assert len(d["slots"]) == d["target"]
    assert targets == {5, 6, 7}
    assert idxs == set(range(7))


def test_eski_modda_plan_4_ile_6_ve_top_yok(monkeypatch):
    monkeypatch.setattr(repost, "MEDIA_SELECTION", "top_viewed_cycle")
    monkeypatch.setattr(repost, "_tr_now", lambda: _day())
    targets = set()
    for _ in range(300):
        d = {"date": "x", "count": 0}
        repost._decide_auto_batch_size(d)
        targets.add(d["target"])
        assert "top_slot_index" not in d
    assert targets == {4, 5, 6}


def test_plan_logu(monkeypatch, capsys):
    monkeypatch.setattr(repost, "MEDIA_SELECTION", repost.DAILY_TOP_MODE)
    monkeypatch.setattr(repost, "_tr_now", lambda: _day())
    repost._decide_auto_batch_size({"date": "x", "count": 0})
    out = capsys.readouterr().out
    assert "Bugünün planı (" in out and "çok izlenen saat" in out


def test_gunluk_tavan_kapida_durdurur(monkeypatch):
    monkeypatch.setattr(repost, "MEDIA_SELECTION", repost.DAILY_TOP_MODE)
    monkeypatch.setattr(repost, "_tr_now", lambda: _day(15, 0))
    monkeypatch.setattr(repost, "DAILY_PUBLISH_LIMIT", 7)
    now = _day(15, 0).timestamp()
    monkeypatch.setattr(repost.time, "time", lambda: now)
    d = {"date": "x", "count": 7, "target": 7, "slots": [int(now) - 1000 * i for i in range(1, 8)],
         "top_slot_index": 2, "top_done": True}
    assert repost._decide_auto_batch_size(d) == 0
    d["count"] = 6
    assert repost._decide_auto_batch_size(d) == 1


def test_tavan_kodda_ve_is_akisinda_7():
    assert repost.DAILY_PUBLISH_LIMIT == 7
    wf = (_ROOT / ".github" / "workflows" / "repost.yml").read_text(encoding="utf-8")
    assert 'DAILY_PUBLISH_LIMIT: "7"' in wf
    assert "MEDIA_SELECTION: ${{ inputs.posts_per_run == 'auto' && 'daily_top_plus_random' || inputs.media_selection || 'daily_top_plus_random' }}" in wf
    assert "default: daily_top_plus_random" in wf
    for old in ("top_viewed_cycle", "random", "most_liked"):
        assert f"- {old}" in wf  # eski modlar seçilebilir kalır
    assert "- daily_top_plus_random" in wf
    assert 'TOP_MIN_VIEWS: "300000"' in wf


# ---------- 3. Seçim ----------

def test_cok_izlenen_turu_azalan_sirayla_ve_basa_doner(env):
    state, order = {}, []
    for day in range(1, 13):  # 5 top video -> 2 tam tur + 2
        daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
        ok, chosen = post(env, state, daily)
        assert ok and daily["top_done"] is True
        order.append(chosen)
    assert order[:5] == ["T1", "T2", "T3", "T4", "T5"]
    assert order[5:10] == ["T1", "T2", "T3", "T4", "T5"]  # tur sonunda en yüksekten başla
    assert order[10:] == ["T1", "T2"]
    assert state["_top_cycle"] == 3


def test_gunde_tam_bir_cok_izlenen_gerisi_300_alti(env):
    for n in (5, 6, 7):
        for k in range(n):
            env.saves.clear()
            state = {}
            daily = new_daily(count=0, target=n, top_slot_index=k, top_done=False)
            picks = []
            for _ in range(n):
                ok, chosen = post(env, state, daily)
                assert ok
                picks.append(chosen)
            views = {v["id"]: v["views"] for v in env.videos}
            tops = [i for i, c in enumerate(picks) if views[c] >= THR]
            assert tops == [k], f"n={n} k={k} picks={picks}"
            assert len(set(picks)) == n  # günde aynı video iki kez gelmez


def test_300_ustu_rastgele_havuza_girmez(env):
    random.seed(5)
    for _ in range(200):
        state = {}
        # top zaten yapılmış gün: yalnız rastgele havuz
        daily = new_daily(count=1, target=6, top_slot_index=0, top_done=True)
        ok, chosen = post(env, state, daily)
        assert ok and chosen.startswith("L")


def test_rastgele_havuz_kendi_turu_ve_hepsi_bitince_tur_artar(env):
    random.seed(11)
    state = {}
    seen = []
    n_low = 12
    for i in range(n_low):
        daily = new_daily(count=1, target=6, top_slot_index=0, top_done=True)
        ok, chosen = post(env, state, daily)
        assert ok
        seen.append(chosen)
    assert sorted(seen) == sorted(f"L{i+1}" for i in range(n_low))  # tur bitmeden tekrar yok
    assert state["_random_cycle"] == 1
    daily = new_daily(count=1, target=6, top_slot_index=0, top_done=True)
    ok, chosen = post(env, state, daily)
    assert ok and chosen.startswith("L")
    assert state["_random_cycle"] == 2


def test_max_reposts_kurali_rastgele_havuzu_tuketmez(env):
    """repost_count >= MAX_REPOSTS_PER_VIDEO olsa bile yeni modda tur mantığı esas."""
    env.mp.setattr(repost, "MAX_REPOSTS_PER_VIDEO", 1)
    random.seed(2)
    state = {f"L{i+1}": {"repost_count": 5, "last_random_cycle_used": 0} for i in range(12)}
    state["_random_cycle"] = 1
    daily = new_daily(count=1, target=6, top_slot_index=0, top_done=True)
    ok, chosen = post(env, state, daily)
    assert ok and chosen.startswith("L")


def test_top_havuz_bossa_rastgeleden_yedek(env, capsys):
    env.videos = [v for v in env.videos if v["views"] < THR]
    state = {}
    daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
    ok, chosen = post(env, state, daily)
    assert ok and chosen.startswith("L")
    assert daily["top_done"] is False  # gerçek çok izlenen yapılmadı
    out = capsys.readouterr().out
    assert "ve üzeri izlenmiş video yok" in out and "rastgele havuzdan yapılacak" in out
    assert "Rastgele (300000 altı): video" in out


def test_rastgele_havuz_bossa_topdan_yedek(env):
    env.videos = [v for v in env.videos if v["views"] >= THR]
    state = {}
    daily = new_daily(count=1, target=5, top_slot_index=0, top_done=True)
    ok, chosen = post(env, state, daily)
    assert ok and chosen == "T1"


def test_top_slot_kacarsa_sonraki_firsatta_yapilir(env):
    """Top slot'ta havuz boştu (yedek yapıldı); sonra havuz dolunca günün topu yine yapılır."""
    state = {}
    daily = new_daily(count=0, target=5, top_slot_index=1, top_done=False)
    ok, chosen = post(env, state, daily)  # count=0 < top_slot_index → rastgele
    assert chosen.startswith("L") and daily["top_done"] is False
    ok, chosen = post(env, state, daily)  # count=1 → top
    assert chosen == "T1" and daily["top_done"] is True
    ok, chosen = post(env, state, daily)
    assert chosen.startswith("L")


def test_planli_olmayan_elle_calistirmada_ilk_paylasim_top(env):
    state = {}
    daily = new_daily()
    ok, chosen = post(env, state, daily)
    assert chosen == "T1" and daily["top_done"] is True
    ok, chosen = post(env, state, daily)
    assert chosen.startswith("L")


def test_indirilemeyen_top_video_atlanir_sirada_ki_secilir(env):
    env.mp.setattr(repost, "fetch_video_bytes_cached", lambda v: None if v["id"] == "T1" else b"x")
    state = {}
    daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
    ok, chosen = post(env, state, daily)
    assert ok and chosen == "T2"
    assert state["T1"]["last_top_cycle_used"] == 1  # zehirli video turu tıkamaz


def test_kendi_paylasimlarimiz_aday_olmaz(env):
    state = {"_posted_ids": ["T1"]}
    daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
    ok, chosen = post(env, state, daily)
    assert chosen == "T2"


# ---------- 4. DRY_RUN ----------

def test_dry_run_state_e_hicbir_sey_yazmaz(env):
    env.mp.setattr(repost, "DRY_RUN", True)
    state = {"_cycle": 2, "T1": {"repost_count": 1, "last_cycle_used": 2}}
    snapshot = copy.deepcopy(state)
    for want_top in (True, False):
        daily = new_daily(count=0 if want_top else 3, target=5, top_slot_index=0, top_done=not want_top)
        env.saves.clear()
        ok, chosen = post(env, state, daily)
        assert ok
        assert state == snapshot, "DRY_RUN state'i değiştirdi"
        assert env.saves == [], "DRY_RUN save_state çağırdı"
        assert daily["count"] == (0 if want_top else 3)
        assert env.published == []


def test_dry_run_indirilemeyen_video_state_yazmaz(env):
    env.mp.setattr(repost, "DRY_RUN", True)
    env.mp.setattr(repost, "fetch_video_bytes_cached", lambda v: None)
    state = {}
    daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
    ok, _ = post(env, state, daily)
    assert ok is False
    assert state == {} and env.saves == []


# ---------- 5. Eski tur verisinden geçiş ----------

def test_eski_tur_verisinden_gecis(env):
    """Eski turda (_cycle=3) T1,T2 bu turda paylaşılmış, T3 önceki turda.
    Yeni top turu: T1,T2 'kullanıldı' → ilk seçim T3; sonra T4, T5; sonra tur 2 → T1."""
    state = {
        "_cycle": 3,
        "T1": {"repost_count": 3, "last_cycle_used": 3},
        "T2": {"repost_count": 3, "last_cycle_used": 3},
        "T3": {"repost_count": 2, "last_cycle_used": 2},
        "L1": {"repost_count": 1, "last_cycle_used": 3},
    }
    order = []
    for _ in range(6):
        daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
        ok, chosen = post(env, state, daily)
        assert ok
        order.append(chosen)
    assert order == ["T3", "T4", "T5", "T1", "T2", "T3"]
    assert state["_top_cycle"] == 2
    assert state["T1"]["last_top_cycle_used"] == 2


def test_gecis_rastgele_havuz_da_eski_turu_sayar(env):
    random.seed(4)
    state = {"_cycle": 3, "L1": {"repost_count": 1, "last_cycle_used": 3}}
    seen = set()
    for _ in range(11):  # L1 hariç 11 düşük video: ilk turda L1 hiç gelmemeli
        daily = new_daily(count=1, target=5, top_slot_index=0, top_done=True)
        ok, chosen = post(env, state, daily)
        seen.add(chosen)
    assert "L1" not in seen and len(seen) == 11


def test_reset_cycle_yeni_anahtarlari_da_siler(env, monkeypatch):
    state = {"_cycle": 3, "_top_cycle": 2, "_random_cycle": 4,
             "T1": {"repost_count": 1, "last_top_cycle_used": 2, "last_random_cycle_used": 1, "last_cycle_used": 3}}
    saved = []
    monkeypatch.setattr(repost, "cleanup_old_videos", lambda: None)
    monkeypatch.setattr(repost, "load_state", lambda: state)
    monkeypatch.setattr(repost, "save_state", lambda st: saved.append(copy.deepcopy(st)))
    monkeypatch.setenv("RESET_CYCLE", "true")
    repost._run()
    assert saved and not any(k in saved[0] for k in ("_cycle", "_top_cycle", "_random_cycle"))
    assert saved[0]["T1"] == {"repost_count": 1}


# ---------- 6. İzlenme okunamazsa (None) ----------

class _R:
    def __init__(self, status=200, body=None):
        self.status_code, self._b, self.text = status, body, "err"
        self.ok = status < 400

    def json(self):
        return self._b


def test_fetch_view_count_hata_none_gercek_sifir_sifir(monkeypatch):
    monkeypatch.setattr(repost, "get_access_token", lambda: "TEST_TOKEN_SECRET")
    ok0 = {"data": [{"name": "views", "values": [{"value": 0}]}]}
    ok5 = {"data": [{"name": "views", "values": [{"value": 5}]}]}
    cases = [(_R(500), None), (_R(200, {"data": []}), None), (_R(200, ok0), 0), (_R(200, ok5), 5)]
    for resp, want in cases:
        monkeypatch.setattr(repost.requests, "get", lambda *a, _r=resp, **k: _r)
        assert repost.fetch_view_count("X1") == want

    def boom(*a, **k):
        raise repost.requests.ConnectionError("TEST_TOKEN_SECRET baglanti koptu")

    monkeypatch.setattr(repost.requests, "get", boom)
    assert repost.fetch_view_count("X1") is None


def test_get_view_counts_none_onbellege_yazilmaz(monkeypatch):
    vals = {"A": None, "B": 0, "C": 900_000}
    monkeypatch.setattr(repost, "fetch_view_count", lambda vid: vals[vid])
    state = {}
    counts = repost.get_view_counts(state, [{"id": k} for k in vals])
    assert counts == vals
    assert "A" not in state["_view_counts"]
    assert state["_view_counts"]["B"]["views"] == 0 and state["_view_counts"]["C"]["views"] == 900_000


def test_okunamayan_video_hicbir_havuza_girmez(env, capsys):
    """T1 (en çok izlenen) okunamıyor: çok izlenen turunda T1 yok (T2 gelir),
    rastgele havuzda da hiç yok (tüm tur boyunca); önbelleğe yazılmaz; log basılır."""
    env.mp.setattr(repost, "get_view_counts", _REAL_GET_VIEW_COUNTS)
    views = {v["id"]: v["views"] for v in env.videos}
    views["T1"] = None
    env.mp.setattr(repost, "fetch_view_count", lambda vid: views[vid])
    state = {}
    daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
    ok, chosen = post(env, state, daily)
    assert ok and chosen == "T2"
    assert "izlenmesi okunamadı, bu çalıştırmada atlandı: 1 video" in capsys.readouterr().out
    assert "T1" not in state["_view_counts"]
    random.seed(8)
    seen = set()
    for _ in range(12):
        d = new_daily(count=1, target=5, top_slot_index=0, top_done=True)
        ok, chosen = post(env, state, d)
        seen.add(chosen)
    assert "T1" not in seen and all(c.startswith("L") for c in seen)


def test_tum_izlenmeler_okunamazsa_paylasim_yapilmaz(env):
    env.mp.setattr(repost, "get_view_counts", _REAL_GET_VIEW_COUNTS)
    env.mp.setattr(repost, "fetch_view_count", lambda vid: None)
    state = {}
    daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
    ok, chosen = post(env, state, daily)
    assert ok is False and env.published == [] and chosen is None


def test_eski_mod_none_izlenmeyi_sifir_sayar_coker_mez(env):
    env.mp.setattr(repost, "MEDIA_SELECTION", "top_viewed_cycle")
    env.mp.setattr(repost, "get_view_counts", lambda st, vids: {v["id"]: (None if v["id"] == "T1" else v["views"]) for v in vids})
    state = {}
    ok, chosen = post(env, state, new_daily())
    assert ok and chosen == "T2"  # T1 (None → 0) sona düştü


# ---------- 7. Atlanan yoklamada günün çok izleneni kaybolmaz ----------

def _simulate_days(env, days, seed, skip, outage_p, state=None):
    """Gate + repost adımlarını sahte saatle çok gün koşturur (ağ yok). Her
    yoklama 15 dk'da bir, 0-10 dk gecikmeli; skip olasılıkla atlanır; outage_p
    olasılıkla 3-8 yoklamalık (45-120 dk) kesinti. Gün başına paylaşımları
    [(zaman, video_id)] olarak döner."""
    rnd = random.Random(seed)
    random.seed(seed + 1)
    clock = {"t": 0.0}
    env.mp.setattr(repost.time, "time", lambda: clock["t"])
    env.mp.setattr(repost, "_tr_now", lambda: datetime.fromtimestamp(clock["t"], TZ))
    env.mp.setattr(repost, "DAILY_PUBLISH_LIMIT", 7)
    state = {} if state is None else state
    views = {v["id"]: v["views"] for v in env.videos}
    per_day = {}
    d0 = datetime(2026, 12, 1, 0, 0, tzinfo=TZ)
    down = 0
    for d in range(days):
        day = d0.timestamp() + d * 86400
        for q in range(96):
            if down > 0:
                down -= 1
                continue
            r = rnd.random()
            if r < skip:
                continue
            if r < skip + outage_p:
                down = rnd.randint(3, 8)
                continue
            clock["t"] = max(clock["t"], day + (3 + 15 * q) * 60 + rnd.uniform(0, 600))
            daily = repost._load_daily(state)
            n = repost._decide_auto_batch_size(daily)
            state["_daily"] = daily
            if n == 0:
                continue
            clock["t"] += rnd.uniform(60, 180)
            daily = repost._load_daily(state)
            if repost._decide_auto_batch_size(daily) == 0:
                continue
            ok, chosen = post(env, state, daily)
            state["_daily"] = daily
            if ok:
                per_day.setdefault(d, []).append((clock["t"], chosen))
    return per_day, views


def test_atlanan_yoklamada_her_gun_tam_bir_cok_izlenen(env):
    """Tohumlu çok günlük simülasyon: %12 atlanan yoklama + %3 olasılıkla 45-120 dk kesintiler; hiçbir
    günde 'çok izlenensiz' gün olmaz, hiçbir gün birden fazla da olmaz."""
    env.mp.setattr(repost, "MEDIA_SELECTION", repost.DAILY_TOP_MODE)
    per_day, views = _simulate_days(env, days=250, seed=17, skip=0.12, outage_p=0.03)
    assert len(per_day) >= 240
    bad = []
    for d, posts in per_day.items():
        tops = [c for _, c in posts if views[c] >= THR]
        if len(tops) != 1:
            bad.append((d, len(tops), len(posts)))
    assert bad == [], f"günün çok izleneni tutmadı: {bad}"


def test_top_son_slotta_ve_sigmayacaksa_simdi_yapilir(monkeypatch):
    """Top son slota düşmüş ama bir sonraki paylaşım 20:40'a yetişmeyecek:
    şimdiki paylaşım top olmalı; yetişecekse beklenmeli."""
    monkeypatch.setattr(repost, "_tr_now", lambda: _day(19, 26))
    monkeypatch.setattr(repost, "DAILY_PUBLISH_LIMIT", 7)
    now = _day(19, 26).timestamp()
    monkeypatch.setattr(repost.time, "time", lambda: now)
    slots = [int(_day(9, 0).timestamp()) + i * 6000 for i in range(5)] + [int(_day(20, 34).timestamp())]
    daily = {"count": 4, "target": 6, "slots": slots, "top_slot_index": 5, "top_done": False}
    # bir sonraki en erken: now + 80 dk = 20:46 > 20:40 → sığmaz → top şimdi
    assert repost._is_top_turn(daily) is True
    # 15:00 + 80 dk = 16:20; sonraki slot 17:30 ≤ 18:10 (20:40 − 150 dk pay) → sığar → top slotunu bekle
    monkeypatch.setattr(repost.time, "time", lambda: _day(15, 0).timestamp())
    monkeypatch.setattr(repost, "_tr_now", lambda: _day(15, 0))
    daily["slots"][5] = int(_day(17, 30).timestamp())
    assert repost._is_top_turn(daily) is False


# ---------- 8. Altyapı hatası ≠ videoya özgü hata ----------

class _HttpResp:
    def __init__(self, status, text="err"):
        self.status_code, self.text = status, text


def _http_error(status, text="err"):
    return repost.requests.HTTPError(f"{status} Error", response=_HttpResp(status, text))


def _used_marks(state, key):
    return {k: e[key] for k, e in state.items() if isinstance(e, dict) and key in e}


def test_altyapi_kesintisinde_top_sirasi_ilerlemez_basa_donmez(env):
    """Her günün ilk yoklamalarında Supabase yüklemesi (5xx) ve bağlantı hatası
    olur; sıra T1..T5, T1..T5 olarak ilerler, hata yüzünden T1'e erken dönmez."""
    state, picks = {}, []
    for day in range(10):
        for attempt in range(4):  # 4 başarısız yoklama (tüm top adayları için aynı hata)
            exc = _http_error(503) if attempt % 2 == 0 else repost.requests.ConnectionError("baglanti koptu")

            def bad_upload(dst, name, _e=exc):
                raise _e

            env.mp.setattr(repost, "upload_video", bad_upload)
            before = _used_marks(state, "last_top_cycle_used")
            daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
            ok, chosen = post(env, state, daily)
            assert ok is False and chosen is None
            assert _used_marks(state, "last_top_cycle_used") == before, "altyapı hatası videoyu 'denendi' işaretledi"
        env.mp.setattr(repost, "upload_video", lambda dst, name: "https://u.test/v.mp4")
        daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
        ok, chosen = post(env, state, daily)
        assert ok
        picks.append(chosen)
    assert picks == ["T1", "T2", "T3", "T4", "T5", "T1", "T2", "T3", "T4", "T5"]


def test_tum_indirmeler_basarisizsa_isaret_yok_sonra_t1(env):
    """Bir yoklamada tüm top adayları indirilemezse (altyapı varsayımı) hiçbiri
    işaretlenmez; sonraki yoklama yine T1'i seçer."""
    env.mp.setattr(repost, "fetch_video_bytes_cached", lambda v: None)
    state = {}
    daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
    ok, _ = post(env, state, daily)
    assert ok is False
    assert all("last_top_cycle_used" not in e for e in state.values() if isinstance(e, dict))
    env.mp.setattr(repost, "fetch_video_bytes_cached", lambda v: b"x")
    ok, chosen = post(env, state, daily)
    assert ok and chosen == "T1"


def test_tek_video_indirilemezse_sonradan_basarili_olunca_isaretlenir(env):
    env.mp.setattr(repost, "fetch_video_bytes_cached", lambda v: None if v["id"] == "T1" else b"x")
    state = {}
    daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
    ok, chosen = post(env, state, daily)
    assert ok and chosen == "T2"
    assert state["T1"]["last_top_cycle_used"] == 1  # videoya özgü: bu turda atlandı


def test_videoya_ozgu_kalici_hatalar_hemen_isaretlenir(env):
    import subprocess
    # (a) ffmpeg açamıyor
    def proc(src, dst, last):
        if "T1" in str(getattr(proc, "cur", "")):
            raise subprocess.CalledProcessError(1, "ffmpeg")
        return {"p": 1}
    # sıradaki video id'sini bilmek için fetch'te kaydet
    def fetch(v):
        proc.cur = v["id"]
        return b"x"
    env.mp.setattr(repost, "fetch_video_bytes_cached", fetch)
    env.mp.setattr(repost, "process_video", proc)
    state = {}
    daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
    ok, chosen = post(env, state, daily)
    assert ok and chosen == "T2" and state["T1"]["last_top_cycle_used"] == 1
    # (b) Supabase 413 "çok büyük": videoya özgü
    def up(dst, name):
        if name.startswith("T3-"):
            raise _http_error(413, "Payload too large")
        return "https://u.test/v.mp4"
    env.mp.setattr(repost, "upload_video", up)
    env.mp.setattr(repost, "process_video", lambda s, d, l: {"p": 1})
    env.mp.setattr(repost, "fetch_video_bytes_cached", lambda v: b"x")
    daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
    ok, chosen = post(env, state, daily)
    assert ok and chosen == "T4" and state["T3"]["last_top_cycle_used"] == 1


def test_altyapi_hatasi_rastgele_havuzda_da_isaretlemez(env):
    env.mp.setattr(repost, "upload_video", lambda d, n: (_ for _ in ()).throw(_http_error(500)))
    state = {}
    daily = new_daily(count=1, target=5, top_slot_index=0, top_done=True)
    ok, _ = post(env, state, daily)
    assert ok is False
    assert all("last_random_cycle_used" not in e for e in state.values() if isinstance(e, dict))


# ---------- 9. Tam eşik sınırı ----------

def test_tam_300000_cok_izlenen_299999_rastgele(env):
    vids = [
        {"id": "E", "view_count": 300_000, "caption": "x"},
        {"id": "U", "view_count": 299_999, "caption": "x"},
    ]
    for want_top, want_id in ((True, "E"), (False, "U")):
        ordered, sel = repost._select_daily_top_plus_random({}, [dict(v) for v in vids], want_top)
        assert [v["id"] for v in ordered] == [want_id]
        assert sel["kind"] == ("top" if want_top else "random")


# ---------- 10. Top adaylarının hepsi kalıcı indirilemiyor: yedek + sayaç ----------

def _top_dead(env):
    """T* (çok izlenen) videolar kalıcı olarak indirilemiyor; L* sağlam."""
    env.mp.setattr(repost, "fetch_video_bytes_cached", lambda v: None if v["id"].startswith("T") else b"x")


def test_tum_top_adaylar_indirilemezse_ayni_yoklamada_normal_paylasim(env, capsys):
    _top_dead(env)
    state = {}
    daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
    ok, chosen = post(env, state, daily)
    assert ok and chosen.startswith("L")          # gün boş geçmedi
    assert daily["count"] == 1                    # normal paylaşım sayıldı
    assert daily["top_done"] is False             # günün topu beklemede
    assert "normal (rastgele) paylaşıma düşülüyor" in capsys.readouterr().out
    assert all(state[f"T{i}"]["download_fail_count"] == 1 for i in range(1, 6))
    # top beklemede: sonraki yoklamada yine top denenir (indirme düzelince T1)
    env.mp.setattr(repost, "fetch_video_bytes_cached", lambda v: b"x")
    ok, chosen = post(env, state, daily)
    assert ok and chosen == "T1" and daily["top_done"] is True
    assert "download_fail_count" not in state["T1"]  # başarı sayacı sıfırladı


def test_uc_ayri_yoklamada_indirilemeyen_video_turda_atlanir(env):
    """Tur sonunda yalnız T1 kalmış ve kalıcı indirilemiyor: 3 ayrı yoklamadan
    sonra T1 'denendi' olur, tur ilerler; azalan sıra korunur (yeni turda T1 sonra T2...)."""
    env.mp.setattr(repost, "fetch_video_bytes_cached", lambda v: None if v["id"] == "T1" else b"x")
    state = {"_top_cycle": 1, **{f"T{i}": {"repost_count": 1, "last_top_cycle_used": 1} for i in range(2, 6)}}
    for poll in (1, 2):
        daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
        ok, chosen = post(env, state, daily)
        assert ok and chosen.startswith("L") and daily["top_done"] is False  # her yoklama normal paylaşım
        assert state["T1"]["download_fail_count"] == poll
        assert "last_top_cycle_used" not in state["T1"]
    daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
    ok, chosen = post(env, state, daily)
    assert ok and chosen.startswith("L")
    assert state["T1"]["last_top_cycle_used"] == 1 and "download_fail_count" not in state["T1"]
    # tur ilerledi: yeni tur 2'de T1 yine ilk sırada denenir, indirilemez, T2 gelir (azalan sıra)
    daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
    ok, chosen = post(env, state, daily)
    assert ok and chosen == "T2" and state["_top_cycle"] == 2
    ok, chosen = post(env, state, new_daily(count=0, target=5, top_slot_index=0, top_done=False))
    assert chosen == "T3"


def test_tum_top_kalici_olu_uc_yoklamada_tur_ilerler_sira_azalan(env):
    """Tüm top adaylar 3 yoklama indirilemiyor → hepsi turda 'denendi'; yoklama 4'te
    indirme düzelince yeni turda en yüksekten (T1) başlar."""
    _top_dead(env)
    state = {}
    for _ in range(3):
        daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
        ok, chosen = post(env, state, daily)
        assert ok and chosen.startswith("L")
    assert all(state[f"T{i}"]["last_top_cycle_used"] == 1 for i in range(1, 6))
    env.mp.setattr(repost, "fetch_video_bytes_cached", lambda v: b"x")
    picks = []
    for _ in range(5):
        daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
        ok, chosen = post(env, state, daily)
        picks.append(chosen)
    assert picks == ["T1", "T2", "T3", "T4", "T5"] and state["_top_cycle"] == 2


def test_supabase_kesintisi_indirme_sayacini_artirmaz(env):
    env.mp.setattr(repost, "upload_video", lambda d, n: (_ for _ in ()).throw(_http_error(503)))
    state = {}
    for _ in range(6):
        daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
        ok, _c = post(env, state, daily)
        assert ok is False
    assert not any("download_fail_count" in e for e in state.values() if isinstance(e, dict))
    assert _used_marks(state, "last_top_cycle_used") == {}


def test_dry_run_indirme_sayaci_yazmaz(env):
    env.mp.setattr(repost, "DRY_RUN", True)
    _top_dead(env)
    state = {}
    snap = copy.deepcopy(state)
    ok, _c = post(env, state, new_daily(count=0, target=5, top_slot_index=0, top_done=False))
    assert state == snap and env.saves == []


def test_top_kalici_olu_cok_gun_normal_paylasimlar_surer(env):
    """Çok günlük (hızlı) senaryo: tüm top adaylar kalıcı indirilemiyor. Her gün 5
    paylaşım da yapılır (normal), duraksama yok; top ilk 3 yoklamadan sonra turda atlanır."""
    _top_dead(env)
    state = {}
    for day in range(6):
        daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
        n = 0
        for _ in range(5):
            ok, chosen = post(env, state, daily)
            if ok:
                n += 1
        assert n == 5, f"gün {day}: {n} paylaşım"
        assert daily["top_done"] is False
    assert state["_top_cycle"] >= 2  # tur ilerledi, T01'de takılı kalmadı


# ---------- 11. Tam kesinti sayaç artırmaz; yoklama başına deneme sınırı ----------

def _counts(state):
    return {k: e["download_fail_count"] for k, e in state.items() if isinstance(e, dict) and "download_fail_count" in e}


def test_tam_kesinti_yoklamasi_hicbir_sayaci_artirmaz(env):
    """Top ve rastgele TÜM indirmeler düşüyor (altyapı kesintisi): hiçbir state
    girdisinde download_fail_count yok, hiçbir video işaretlenmedi; art arda 5
    kesinti yoklamasında da öyle. İndirme düzelince T1 gelir."""
    env.mp.setattr(repost, "fetch_video_bytes_cached", lambda v: None)
    state = {}
    snap = copy.deepcopy(state)
    for _ in range(5):
        ok, _c = post(env, state, new_daily(count=0, target=5, top_slot_index=0, top_done=False))
        assert ok is False
        assert _counts(state) == {}
        assert _used_marks(state, "last_top_cycle_used") == {} and _used_marks(state, "last_random_cycle_used") == {}
    assert env.saves == []  # değişiklik olmadığı için kayıt da yok
    env.mp.setattr(repost, "fetch_video_bytes_cached", lambda v: b"x")
    ok, chosen = post(env, state, new_daily(count=0, target=5, top_slot_index=0, top_done=False))
    assert ok and chosen == "T1"


def test_kesinti_sonra_basari_ertelenen_sayaclari_yazar(env):
    """Yoklamada önce top adayları düşer, sonra yedek rastgele video inerse (altyapı
    sağlam) ertelenen top sayaçları yazılır."""
    _top_dead(env)
    state = {}
    ok, chosen = post(env, state, new_daily(count=0, target=5, top_slot_index=0, top_done=False))
    assert ok and chosen.startswith("L")
    assert _counts(state) == {f"T{i}": 1 for i in range(1, 6)}


def _count_fetches(env, dead_prefixes):
    calls = []

    def fetch(v):
        calls.append(v["id"])
        return None if v["id"].startswith(dead_prefixes) else b"x"

    env.mp.setattr(repost, "fetch_video_bytes_cached", fetch)
    return calls


def test_top_kanali_en_cok_6_aday_dener_sonra_normale_duser(env, capsys):
    env.videos = make_videos(n_top=12, n_low=12)
    calls = _count_fetches(env, ("T",))
    state = {}
    daily = new_daily(count=0, target=5, top_slot_index=0, top_done=False)
    ok, chosen = post(env, state, daily)
    assert ok and chosen.startswith("L")
    assert [c for c in calls if c.startswith("T")] == [f"T{i}" for i in range(1, 7)]  # en çok 6, azalan
    out = capsys.readouterr().out
    assert "Deneme sınırına ulaşıldı (6 aday)" in out
    assert not any(k in state for k in ("T7", "T8", "T9", "T10", "T11", "T12"))  # denenmeyenler işaretsiz/sayaçsız
    assert _counts(state) == {f"T{i}": 1 for i in range(1, 7)}
    # 3 ayrı yoklama sonra T1..T6 turdan düşer; 4. yoklamada sıra T7'den devam eder (azalan)
    for _ in range(2):
        post(env, state, new_daily(count=0, target=5, top_slot_index=0, top_done=False))
    assert all(state[f"T{i}"]["last_top_cycle_used"] == 1 for i in range(1, 7))
    calls.clear()
    env.mp.setattr(repost, "fetch_video_bytes_cached", lambda v: b"x")
    ok, chosen = post(env, state, new_daily(count=0, target=5, top_slot_index=0, top_done=False))
    assert ok and chosen == "T7"


def test_normal_kanal_en_cok_12_aday_dener_ve_yoklama_paylasimsiz_biter(env, capsys):
    env.videos = make_videos(n_top=12, n_low=40)
    calls = _count_fetches(env, ("T", "L"))   # tam kesinti
    state = {}
    ok, _c = post(env, state, new_daily(count=0, target=5, top_slot_index=0, top_done=False))
    assert ok is False and env.published == []
    assert len([c for c in calls if c.startswith("T")]) == 6
    assert len([c for c in calls if c.startswith("L")]) == 12
    out = capsys.readouterr().out
    assert out.count("Deneme sınırına ulaşıldı") == 2
    assert _counts(state) == {}            # tam kesinti: sayaç yok


def test_normal_kanal_tum_adaylar_olu_12de_durur_sayac_yok(env):
    """Normal havuzun tüm adayları kalıcı ölü (top sağlam ama normal turda
    kullanılmaz): yoklama 12 denemede durur, paylaşımsız biter, başarılı hiçbir
    indirme olmadığı için sayaç yazılmaz."""
    env.videos = make_videos(n_top=3, n_low=40)
    random.seed(3)
    calls = _count_fetches(env, ("L",))   # tüm L'ler ölü, T'ler sağlam
    state = {}
    daily = new_daily(count=1, target=5, top_slot_index=0, top_done=True)   # normal turu
    ok, _c = post(env, state, daily)
    assert ok is False
    assert len(calls) == 12 and _counts(state) == {}   # hiç başarı yok → sayaç yok
