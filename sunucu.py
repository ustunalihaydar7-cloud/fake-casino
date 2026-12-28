"""Rulet sunucusu (tek kişilik ve online). index.html ile aynı klasörde durmalı. Durdurmak için Ctrl+C."""
import hashlib
import http.server
import json
import os
import pathlib
import secrets
import socket
import threading
import time
from urllib.parse import parse_qs, urlparse

PORT = int(os.environ.get("PORT", "8080"))
SAYFA = pathlib.Path(__file__).with_name("index.html")
HARFLER = "ABCDEFGHJKMNPRSTUVYZ23456789"
KIRMIZI = {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}
BEKLEME = 30        # ilk "Hazır"dan sonra en fazla bu kadar beklenir
DONUS = 11          # çark dönerken bahis kapalı
KOPMA = 45          # bu kadar saniye ses vermeyen oyuncu odadan çıkar
AZAMI_ODA = 200
AZAMI_IZLEYICI = 10
AZAMI_HESAP = 5000
TEPKILER = ("👍", "😂", "😮", "😡", "🎉", "🍀")
KLASOR = pathlib.Path(__file__).parent
HESAP_DOSYASI = KLASOR / "hesaplar.json"


def bahis_alanlari():
    """anahtar -> (kapsanan sayılar, oyuncu başı üst sınır). Sayfadaki masayla aynı olmalı."""
    hepsi = range(1, 37)
    a = {f"n{n}": ([n], 100) for n in range(37)}
    for c in (1, 2, 3):
        a[f"col{c}"] = ([n for n in hepsi if n % 3 == c % 3], 500)
    for d in range(3):
        a[f"doz{d}"] = (list(range(d * 12 + 1, d * 12 + 13)), 500)
    for ad, kosul in (("low", lambda n: n <= 18), ("even", lambda n: n % 2 == 0),
                      ("red", lambda n: n in KIRMIZI), ("black", lambda n: n not in KIRMIZI),
                      ("odd", lambda n: n % 2 == 1), ("high", lambda n: n >= 19)):
        a[ad] = ([n for n in hepsi if kosul(n)], 1000)

    def ic(*s):
        a["i" + "-".join(map(str, s))] = (list(s), len(s) * 100)

    for n in hepsi:
        if n <= 33:
            ic(n, n + 3)
        if n % 3:
            ic(n, n + 1)
            if n <= 33:
                ic(n, n + 1, n + 3, n + 4)
    for n in range(1, 35, 3):
        ic(n, n + 1, n + 2)
        if n <= 31:
            ic(*range(n, n + 6))
    for s in ((0, 1), (0, 2), (0, 3), (0, 1, 2), (0, 2, 3), (0, 1, 2, 3)):
        ic(*s)
    return a


def zar_alanlari():
    """anahtar -> (kazandıran sonuç testi, geri ödeme katı, oyuncu başı üst sınır)."""
    uc = lambda z: z[0] == z[1] == z[2]
    a = {"kucuk": (lambda z: 4 <= sum(z) <= 10 and not uc(z), 2, 1000),
         "buyuk": (lambda z: 11 <= sum(z) <= 17 and not uc(z), 2, 1000),
         "uclu": (uc, 31, 100)}
    oran = {4: 60, 5: 30, 6: 17, 7: 12, 8: 8, 9: 6, 10: 6, 11: 6, 12: 6, 13: 8, 14: 12, 15: 17, 16: 30, 17: 60}
    for t, o in oran.items():
        a[f"t{t}"] = (lambda z, t=t: sum(z) == t, o + 1, 100)
    return a


ALANLAR = bahis_alanlari()
OYUNLAR = {
    "rulet": {k: (lambda n, s=frozenset(nums): n in s, 36 // len(nums), ust) for k, (nums, ust) in ALANLAR.items()},
    "zar": zar_alanlari(),
}
odalar = {}
kosul = threading.Condition()


class Hata(Exception):
    def __init__(self, mesaj, kod=400):
        super().__init__(mesaj)
        self.kod = kod


def temiz_ad(ad):
    ad = " ".join("".join(c for c in str(ad) if c.isprintable()).split())[:14]
    if len(ad) < 2:
        raise Hata("Kullanıcı adı en az 2 karakter olmalı.")
    return ad


def hesaplari_oku():
    try:
        return json.loads(HESAP_DOSYASI.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        # Bozuk dosyanın üstüne yazıp herkesin hesabını silmeyelim.
        raise SystemExit("hesaplar.json bozuk. Yedekle ya da sil, sonra yeniden başlat.")


hesaplar = hesaplari_oku()
hatali = {}


def hesaplari_yaz():
    gecici = HESAP_DOSYASI.with_suffix(".tmp")
    gecici.write_text(json.dumps(hesaplar, ensure_ascii=False), encoding="utf-8")
    os.replace(gecici, HESAP_DOSYASI)


def ozet(pin, tuz):
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(tuz), 100_000).hex()


def giris(ad, pin):
    """PIN yazılmadıysa misafir (None). Yazıldıysa hesap açılır ya da doğrulanır."""
    pin = str(pin or "")
    anahtar = ad.casefold()
    if not pin:
        if anahtar in hesaplar:
            raise Hata("Bu isim kayıtlı bir hesap. PIN'ini yaz ya da başka isim seç.")
        return None
    if not (pin.isdigit() and 4 <= len(pin) <= 8):
        raise Hata("PIN 4-8 rakam olmalı.")
    sayi, ne_zaman = hatali.get(anahtar, (0, 0))
    if sayi >= 5 and time.time() - ne_zaman < 60:
        raise Hata("Çok fazla yanlış deneme. Bir dakika bekle.")
    h = hesaplar.get(anahtar)
    if not h:
        if len(hesaplar) >= AZAMI_HESAP:
            raise Hata("Hesap sınırı doldu.")
        tuz = secrets.token_hex(16)
        hesaplar[anahtar] = dict(ad=ad, tuz=tuz, ozet=ozet(pin, tuz), bakiye=1000, alinan=1000,
                                 tur=0, net=0, enbuyuk=0)
        hesaplari_yaz()
    elif not secrets.compare_digest(ozet(pin, h["tuz"]), h["ozet"]):
        hatali[anahtar] = (sayi + 1, time.time())
        raise Hata("PIN yanlış.")
    hatali.pop(anahtar, None)
    return anahtar


def kaydet(oda, o):
    """Kalıcı odada masadaki fişler de hesaba sayılır: sunucu kapanırsa para kaybolmaz."""
    if oda["ayar"]["para"] == 0 and o["hesap"] and not o["izleyici"]:
        h = hesaplar[o["hesap"]]
        h["bakiye"], h["alinan"] = o["bakiye"] + sum(o["bahis"].values()), o["alinan"]
        hesaplari_yaz()


def oturanlar(oda):
    return [o for o in oda["oyuncular"].values() if not o["izleyici"]]


def koltuga_otur(oda, o):
    para = oda["ayar"]["para"]
    if para == 0:
        if not o["hesap"]:
            raise Hata("Bu oda kalıcı bakiyeyle oynanıyor: PIN yazarak katıl.")
        if any(p is not o and p["hesap"] == o["hesap"] and not p["izleyici"]
               and r["ayar"]["para"] == 0 for r in odalar.values() for p in r["oyuncular"].values()):
            raise Hata("Bu hesap zaten başka bir masada oynuyor.")
        h = hesaplar[o["hesap"]]
        o["bakiye"], o["alinan"] = h["bakiye"], h["alinan"]
    else:
        o["bakiye"] = o["alinan"] = para
    o["koltuk"] = min(set(range(4)) - {p["koltuk"] for p in oturanlar(oda)})
    o["izleyici"] = False


def yeni_oyuncu(oda, ad, hesap, izle=False):
    o = dict(ad=ad, hesap=hesap, koltuk=None, izleyici=True, bakiye=0, alinan=0, bahis={}, hamle=[], son={},
             hazir=False, gorulme=time.time(), tur=0, enbuyuk=0, mesaj_ani=0)
    if not izle and len(oturanlar(oda)) < oda["kisi"]:
        koltuga_otur(oda, o)
    elif len(oda["oyuncular"]) - len(oturanlar(oda)) >= AZAMI_IZLEYICI:
        raise Hata("Oda dolu.")
    anahtar = secrets.token_urlsafe(18)
    oda["oyuncular"][anahtar] = o
    oda["sahip"] = oda["sahip"] or anahtar
    return anahtar


def mesaj(oda, ad, metin, koltuk=None):
    oda["mesaj_no"] += 1
    oda["mesajlar"] = (oda["mesajlar"] + [dict(no=oda["mesaj_no"], ad=ad, metin=metin, koltuk=koltuk)])[-30:]


def degisti(oda):
    oda["surum"] += 1
    kosul.notify_all()


def cevir(oda):
    masa = oturanlar(oda)
    for o in masa:
        # Masa alt sınırının altında kalan bahis iade edilir.
        if 0 < sum(o["bahis"].values()) < 5:
            o["bakiye"] += sum(o["bahis"].values())
            o["bahis"] = {}
    oda["sure"] = None
    for o in masa:
        o["hazir"] = False
    if not any(o["bahis"] for o in masa):
        return degisti(oda)
    oyun = OYUNLAR[oda["oyun"]]
    n = secrets.randbelow(37) if oda["oyun"] == "rulet" else [secrets.randbelow(6) + 1 for _ in range(3)]
    sonuc = []
    for o in masa:
        yatan = sum(o["bahis"].values())
        odenen = sum(v * oyun[k][1] for k, v in o["bahis"].items() if oyun[k][0](n))
        sonuc.append(dict(koltuk=o["koltuk"], ad=o["ad"], bahis=o["bahis"], odenen=odenen, once=o["bakiye"]))
        o["bakiye"] += odenen
        if yatan:
            o["tur"] += 1
            o["enbuyuk"] = max(o["enbuyuk"], odenen)
            if o["hesap"]:
                h = hesaplar[o["hesap"]]
                h["tur"] += 1
                h["net"] += odenen - yatan
                h["enbuyuk"] = max(h["enbuyuk"], odenen)
        o["son"], o["bahis"], o["hamle"] = o["bahis"] or o["son"], {}, []
        kaydet(oda, o)
    if any(o["hesap"] for o in masa):
        hesaplari_yaz()
    oda["tur"] += 1
    oda["oynanan"] += 1
    oda["sonuc"] = dict(tur=oda["tur"], n=n, oyuncular=sonuc)
    oda["gecmis"] = [n if oda["oyun"] == "rulet" else sum(n)] + oda["gecmis"][:11]
    oda["kilit"] = time.time() + DONUS
    if oda["ayar"]["turlar"] and oda["oynanan"] >= oda["ayar"]["turlar"]:
        en = max(o["bakiye"] - o["alinan"] for o in masa)
        oda["bitti"] = [o["ad"] for o in masa if o["bakiye"] - o["alinan"] == en]
    degisti(oda)


def herkes_hazirsa(oda):
    masa = oturanlar(oda)
    if masa and all(o["hazir"] for o in masa):
        cevir(oda)


def cikar(kod, anahtar):
    oda = odalar[kod]
    o = oda["oyuncular"].pop(anahtar, None)
    if o:
        o["bakiye"] += sum(o["bahis"].values())
        o["bahis"] = {}
        kaydet(oda, o)
        mesaj(oda, None, f"{o['ad']} ayrıldı.")
    if not oda["oyuncular"]:
        del odalar[kod]
        kosul.notify_all()
        return
    if oda["sahip"] == anahtar:
        oda["sahip"] = next(iter(oda["oyuncular"]))
    degisti(oda)
    herkes_hazirsa(oda)


def saat():
    while True:
        time.sleep(1)
        with kosul:
            simdi = time.time()
            for kod in list(odalar):
                for anahtar, o in list(odalar[kod]["oyuncular"].items()):
                    if simdi - o["gorulme"] > KOPMA:
                        cikar(kod, anahtar)
                oda = odalar.get(kod)
                if oda and oda["sure"] and simdi >= oda["sure"]:
                    cevir(oda)


def gorunum(oda, kod, anahtar):
    ben = oda["oyuncular"][anahtar]
    masa = sorted(oturanlar(oda), key=lambda o: o["koltuk"])
    h = hesaplar.get(ben["hesap"]) if ben["hesap"] else None
    return dict(
        kod=kod, surum=oda["surum"], oyun=oda["oyun"], kisi=oda["kisi"], ayar=oda["ayar"], tur=oda["tur"],
        oynanan=oda["oynanan"], bitti=oda["bitti"], sonuc=oda["sonuc"], gecmis=oda["gecmis"],
        mesajlar=oda["mesajlar"], sahip=oda["sahip"] == anahtar,
        kalan=max(0, round(oda["sure"] - time.time())) if oda["sure"] else None,
        ben=dict(koltuk=ben["koltuk"], izleyici=ben["izleyici"], bakiye=ben["bakiye"], alinan=ben["alinan"],
                 son=ben["son"], hesap=h and dict(tur=h["tur"], net=h["net"], enbuyuk=h["enbuyuk"])),
        izleyiciler=[o["ad"] for o in oda["oyuncular"].values() if o["izleyici"]],
        oyuncular=[dict(koltuk=o["koltuk"], ad=o["ad"], bakiye=o["bakiye"], bahis=o["bahis"], hazir=o["hazir"],
                        net=o["bakiye"] + sum(o["bahis"].values()) - o["alinan"], tur=o["tur"],
                        enbuyuk=o["enbuyuk"]) for o in masa])


def bul(veri):
    oda = odalar.get(str(veri.get("kod", "")).upper())
    anahtar = str(veri.get("anahtar", ""))
    if oda and anahtar in oda["atilan"]:
        raise Hata("Kurucu seni odadan çıkardı.", 410)
    if not oda or anahtar not in oda["oyuncular"]:
        raise Hata("Oda kapandı ya da bağlantın düştü.", 410)
    return oda, anahtar


def secim(deger, izinli, varsayilan):
    if deger is None:
        return varsayilan
    if type(deger) is not int or deger not in izinli:
        raise Hata("Geçersiz oda ayarı.")
    return deger


def islem(ad, veri):
    if ad == "kur":
        isim, kisi = temiz_ad(veri.get("ad")), veri.get("kisi")
        if kisi not in (2, 3, 4):
            raise Hata("Oda 2, 3 ya da 4 kişilik olabilir.")
        oyun = veri.get("oyun", "rulet")
        if oyun not in ("rulet", "zar"):
            raise Hata("Bilinmeyen oyun.")
        ayar = dict(para=secim(veri.get("para"), (0, 500, 1000, 5000), 1000),
                    sure=secim(veri.get("sure"), (15, 30, 60), BEKLEME),
                    limit=secim(veri.get("limit"), (1, 2, 5), 1),
                    turlar=secim(veri.get("turlar"), (0, 5, 10, 20, 50), 0))
        if len(odalar) >= AZAMI_ODA:
            raise Hata("Sunucu dolu, biraz sonra dene.")
        hesap = giris(isim, veri.get("pin"))
        if ayar["para"] == 0 and not hesap:
            raise Hata("Kalıcı bakiyeli oda için PIN yaz.")
        kod = "".join(secrets.choice(HARFLER) for _ in range(6))
        while kod in odalar:
            kod = "".join(secrets.choice(HARFLER) for _ in range(6))
        oda = odalar[kod] = dict(kisi=kisi, oyun=oyun, ayar=ayar, oyuncular={}, surum=0, tur=0, oynanan=0,
                                 bitti=None, sonuc=None, gecmis=[], sure=None, kilit=0, sahip=None,
                                 mesajlar=[], mesaj_no=0, yasak=set(), atilan=set())
        try:
            return dict(kod=kod, anahtar=yeni_oyuncu(oda, isim, hesap))
        except Hata:
            del odalar[kod]
            raise
    if ad == "katil":
        isim, kod = temiz_ad(veri.get("ad")), str(veri.get("kod", "")).strip().upper()
        oda = odalar.get(kod)
        if not oda:
            raise Hata("Bu davet koduyla bir oda yok.")
        if isim.casefold() in oda["yasak"]:
            raise Hata("Bu odadan çıkarıldın.")
        if any(o["ad"].casefold() == isim.casefold() for o in oda["oyuncular"].values()):
            raise Hata("Bu isim odada kullanılıyor, başka bir isim seç.")
        anahtar = yeni_oyuncu(oda, isim, giris(isim, veri.get("pin")), bool(veri.get("izle")))
        mesaj(oda, None, f"{isim} {'izliyor' if oda['oyuncular'][anahtar]['izleyici'] else 'masaya oturdu'}.")
        degisti(oda)
        return dict(kod=kod, anahtar=anahtar)

    oda, anahtar = bul(veri)
    o = oda["oyuncular"][anahtar]
    o["gorulme"] = time.time()
    if ad == "cik":
        cikar(str(veri["kod"]).upper(), anahtar)
        return {}
    if ad == "mesaj":
        metin = " ".join("".join(c for c in str(veri.get("metin", "")) if c.isprintable()).split())[:120]
        if not metin:
            return {}
        if time.time() - o["mesaj_ani"] < 0.7:
            raise Hata("Biraz yavaş yaz.")
        o["mesaj_ani"] = time.time()
        mesaj(oda, o["ad"], metin, o["koltuk"])
        degisti(oda)
        return {}
    if ad == "at":
        if oda["sahip"] != anahtar:
            raise Hata("Yalnızca oda kurucusu atabilir.")
        hedef = next((k for k, p in oda["oyuncular"].items() if p["ad"] == veri.get("hedef") and k != anahtar), None)
        if not hedef:
            raise Hata("Oyuncu bulunamadı.")
        oda["yasak"].add(oda["oyuncular"][hedef]["ad"].casefold())
        oda["atilan"].add(hedef)
        cikar(str(veri["kod"]).upper(), hedef)
        return {}
    if time.time() < oda["kilit"]:
        raise Hata("Bahisler kapalı, sonuç gösteriliyor.")
    if ad == "otur":
        if not o["izleyici"]:
            return {}
        if len(oturanlar(oda)) >= oda["kisi"]:
            raise Hata("Boş koltuk yok.")
        koltuga_otur(oda, o)
        mesaj(oda, None, f"{o['ad']} masaya oturdu.")
        degisti(oda)
        return {}
    if ad == "yeni":
        if oda["sahip"] != anahtar or not oda["bitti"]:
            raise Hata("Yeni oyunu yalnızca kurucu, oyun bitince başlatabilir.")
        oda["bitti"], oda["oynanan"], oda["gecmis"] = None, 0, []
        for p in oturanlar(oda):
            if oda["ayar"]["para"]:
                p["bakiye"] = p["alinan"] = oda["ayar"]["para"]
            p["tur"] = p["enbuyuk"] = 0
        degisti(oda)
        return {}
    if o["izleyici"]:
        raise Hata("İzleyiciler bahis yapamaz.")
    if oda["bitti"]:
        raise Hata("Oyun bitti.")
    if ad == "bahis":
        liste = veri.get("bahisler")
        if not isinstance(liste, dict) or not liste:
            raise Hata("Önce bir bahis koy.")
        oyun = OYUNLAR[oda["oyun"]]
        # Hepsi uygunsa konur, yoksa hiçbiri.
        for k, v in liste.items():
            if k not in oyun or type(v) is not int or v <= 0:
                raise Hata("Geçersiz bahis.")
            if o["bahis"].get(k, 0) + v > oyun[k][2] * oda["ayar"]["limit"]:
                raise Hata("Masa üst sınırı aşılıyor.")
        if sum(liste.values()) > o["bakiye"]:
            raise Hata("Bakiyen yetersiz.")
        for k, v in liste.items():
            o["bahis"][k] = o["bahis"].get(k, 0) + v
            o["bakiye"] -= v
            o["hamle"].append((k, v))
        o["hazir"] = False
    elif ad in ("geri", "temizle"):
        while o["hamle"]:
            k, v = o["hamle"].pop()
            o["bahis"][k] -= v
            if not o["bahis"][k]:
                del o["bahis"][k]
            o["bakiye"] += v
            if ad == "geri":
                break
        o["hazir"] = False
    elif ad == "hazir":
        if 0 < sum(o["bahis"].values()) < 5:
            raise Hata("Masa alt sınırı toplam $5.")
        o["hazir"] = not o["hazir"]
        if not any(p["hazir"] for p in oturanlar(oda)):
            oda["sure"] = None
        elif not oda["sure"]:
            oda["sure"] = time.time() + oda["ayar"]["sure"]
    elif ad == "kasa":
        if o["bakiye"] + sum(o["bahis"].values()) >= 5:
            raise Hata("Kasadan para yalnızca bakiyen $5'in altındayken alınır.")
        o["bakiye"] += 1000
        o["alinan"] += 1000
    else:
        raise Hata("Bilinmeyen işlem.", 404)
    kaydet(oda, o)
    degisti(oda)
    herkes_hazirsa(oda)
    return {}


class Isleyici(http.server.BaseHTTPRequestHandler):
    timeout = 60

    def yolla(self, kod, veri, tur="application/json; charset=utf-8"):
        govde = veri if isinstance(veri, bytes) else json.dumps(veri).encode()
        self.send_response(kod)
        self.send_header("Content-Type", tur)
        self.send_header("Content-Length", str(len(govde)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(govde)

    def do_HEAD(self):
        self.do_GET()

    # Yalnızca oyun sayfası ve oyun uçları sunulur, klasördeki başka dosyalar dışarı açılmaz.
    def do_GET(self):
        yol = urlparse(self.path)
        if yol.path in ("/", "/index.html"):
            return self.yolla(200, SAYFA.read_bytes(), "text/html; charset=utf-8")
        if yol.path == "/api/ping":
            yerel = f"http://{yerel_ip()}:{PORT}"
            tunel = ""
            try:
                t = (KLASOR / ".tunel_url").read_text(encoding="utf-8").strip()
                if t.startswith("https://") or t.startswith("http://"):
                    tunel = t
            except OSError:
                pass
            return self.yolla(200, {"rulet": True, "adres": tunel or yerel, "yerel": yerel, "tunel": tunel or None})
        if yol.path == "/api/tablo":
            with kosul:
                sira = sorted((h for h in hesaplar.values() if h["tur"]), key=lambda h: -h["net"])[:10]
                return self.yolla(200, [dict(ad=h["ad"], net=h["net"], tur=h["tur"]) for h in sira])
        # Ana ekrana uygulama gibi eklemek için gerekenler
        if yol.path == "/manifest.webmanifest":
            return self.yolla(200, dict(name="Sanal Rulet", short_name="Rulet", start_url="/", display="standalone",
                                        background_color="#0d0908", theme_color="#14573c",
                                        icons=[dict(src=f"/ikon{b}.png", sizes=f"{b}x{b}", type="image/png")
                                               for b in (192, 512)]), "application/manifest+json")
        if yol.path in ("/ikon192.png", "/ikon512.png"):
            return self.yolla(200, (KLASOR / yol.path[1:]).read_bytes(), "image/png")
        if yol.path == "/sw.js":
            return self.yolla(200, b"self.addEventListener('fetch', () => {});", "text/javascript")
        if yol.path != "/api/durum":
            return self.send_error(404)
        veri = {k: v[0] for k, v in parse_qs(yol.query).items()}
        try:
            with kosul:
                oda, anahtar = bul(veri)
                oda["oyuncular"][anahtar]["gorulme"] = time.time()
                # Uzun bekleme: bir şey değişene kadar (en çok 20 sn) cevap verilmez.
                kosul.wait_for(lambda: str(oda["surum"]) != veri.get("surum")
                               or anahtar not in oda["oyuncular"], timeout=20)
                bul(veri)
                cevap = gorunum(oda, veri["kod"].upper(), anahtar)
            self.yolla(200, cevap)
        except Hata as h:
            self.yolla(h.kod, {"hata": str(h)})

    def do_POST(self):
        try:
            boy = int(self.headers.get("Content-Length", 0))
            if not 0 < boy <= 20000 or not self.path.startswith("/api/"):
                raise Hata("Geçersiz istek.")
            # JSON zorunlu: başka siteler tarayıcı üzerinden sessizce istek gönderemesin.
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                raise Hata("Geçersiz istek.")
            veri = json.loads(self.rfile.read(boy))
            if not isinstance(veri, dict):
                raise Hata("Geçersiz istek.")
            with kosul:
                cevap = islem(self.path[5:], veri)
            self.yolla(200, cevap)
        except Hata as h:
            self.yolla(h.kod, {"hata": str(h)})
        except ValueError:
            self.yolla(400, {"hata": "Geçersiz istek."})

    def log_message(self, *args):
        pass


class Sunucu(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # tarayıcı bağlantıyı yarıda kesince pencere hata dökmesin


def yerel_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


if __name__ == "__main__":
    if not SAYFA.is_file():
        raise SystemExit("index.html bulunamadı. sunucu.py ile aynı klasöre koy.")
    try:
        sunucu = Sunucu(("0.0.0.0", PORT), Isleyici)
    except OSError:
        raise SystemExit(f"{PORT} numaralı port dolu. Açık kalmış başka bir sunucu penceresini kapat.")
    threading.Thread(target=saat, daemon=True).start()
    print(f"Bu bilgisayarda:    http://localhost:{PORT}", flush=True)
    print(f"Aynı Wi-Fi'daki cihazlarda: http://{yerel_ip()}:{PORT}", flush=True)
    try:
        sunucu.serve_forever()
    except KeyboardInterrupt:
        pass
