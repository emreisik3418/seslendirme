"""Video karelerinden konusan karakter: yuvarlak cercevede yuz, agiz ve goz kirpma GERCEK karelerden.

KARAKTER_KARELER klasorundeki (jpg/png) kareler kullanilir (repoya konmaz):
  - agzi en kapali, gozleri acik kare TABAN olur (yuzun geri kalani hep bu kareden)
  - diger karelerin AGIZ bolgesi, tabana gore hizalanip yumusak kenarla yerlestirilir
  - gozleri kapali bir kare varsa GOZ bolgesi kirpma icin kullanilir
Hizalama: her karede tabanin yuz ust yarisi (kaslar, gozler, burun) farkli olcek ve konumlarda aranir
(normalize capraz korelasyon); kadraj / yakinlik farkli ekran goruntuleri de olur.
Agiz secimi ses siddetinden; bas hareketi, kas kaldirma ve cerceve fotograf karakteriyle ayni.
"""
import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

import config
from services import foto_karakter as fk
from services.foto_karakter import FPS, Durum, FotoHatasi, boyut, cap, konum, oran, sag_alan  # noqa: F401

UZANTILAR = (".jpg", ".jpeg", ".png", ".webp", ".bmp")


@dataclass
class Kare:
    ad: str
    rgb: np.ndarray          # tabana hizalanmis (taban boyutunda) goruntu
    aciklik: float           # agiz acikligi olcusu (0 kapali)
    goz_acik: float          # goz bolgesindeki koyu (iris) piksel orani
    skor: float              # hizalama benzerligi (0-1)


# ------------------------------------------------------------ yardimcilar
def klasor() -> Path | None:
    yol = getattr(config, "KARAKTER_KARELER", None)
    return Path(yol) if yol and Path(yol).is_dir() else None


def dosyalar() -> list[Path]:
    k = klasor()
    if not k:
        return []
    return sorted(p for p in k.iterdir() if p.suffix.lower() in UZANTILAR and not p.name.startswith("."))


def tanimli_mi() -> bool:
    return len(dosyalar()) >= 2


_ROLLER = (("kapali", 0.0), ("kapalı", 0.0), ("taban", 0.0), ("yarim", 0.35), ("yarım", 0.35),
           ("genis", 1.0), ("geniş", 1.0), ("gulumse", 1.0), ("gülümse", 1.0), ("acik", 0.7), ("açık", 0.7))


def _ad_rolu(ad: str) -> tuple[float | None, bool]:
    """Dosya adindan rol: (agiz acikligi 0-1 veya None, goz kirpma karesi mi).
    Ornek adlar: kapali.png, yarim.png, acik.png, genis.png, kirpma.png (veya 'goz_kapali')."""
    a = ad.lower()
    kirpma = any(k in a for k in ("kirp", "kırp", "goz_kapali", "göz_kapalı", "gozkapali", "blink"))
    if kirpma:
        return None, True
    for anahtar, deger in _ROLLER:
        if anahtar in a:
            return deger, False
    return None, False


def _gri(a: np.ndarray) -> np.ndarray:
    return a[..., 0] * 0.299 + a[..., 1] * 0.587 + a[..., 2] * 0.114


def _ncc(hedef: np.ndarray, sablon: np.ndarray) -> tuple[float, int, int]:
    """Normalize capraz korelasyon (FFT). Doner: (en iyi skor, x, y) - sablonun sol ust kosesi."""
    hedef = np.asarray(hedef, np.float64)          # integral goruntude float32 hassasiyeti yetmez
    sablon = np.asarray(sablon, np.float64)
    H, W = hedef.shape
    h, w = sablon.shape
    if h >= H or w >= W:
        return -1.0, 0, 0
    t = sablon - sablon.mean()
    tn = math.sqrt(float((t * t).sum())) + 1e-6
    F = np.fft.rfft2(hedef, s=(H, W))
    G = np.fft.rfft2(t[::-1, ::-1], s=(H, W))
    pay = np.fft.irfft2(F * G, s=(H, W))[h - 1:H, w - 1:W]
    # yerel standart sapma: integral goruntuyle
    ii = np.pad(hedef, ((1, 0), (1, 0))).cumsum(0).cumsum(1)
    ii2 = np.pad(hedef * hedef, ((1, 0), (1, 0))).cumsum(0).cumsum(1)

    def pencere(m):
        return m[h:, w:] - m[:-h, w:] - m[h:, :-w] + m[:-h, :-w]

    n = h * w
    top, top2 = pencere(ii), pencere(ii2)
    var = np.maximum(top2 - top * top / n, n * 4.0)      # duz bolgelerde (std < 2) patlamasin
    skor = pay / (np.sqrt(var) * tn)
    y, x = np.unravel_index(int(np.argmax(skor)), skor.shape)
    return float(skor[y, x]), int(x), int(y)


def _hizala(taban: np.ndarray, kare: np.ndarray, kutu) -> tuple[np.ndarray, float]:
    """kare'yi taban koordinatlarina getirir. kutu: tabanda yuz ust yarisi (x0, y0, x1, y1).
    Once kucultulmus goruntude olcek / konum aranir, sonra tam cozunurlukte inceltilir."""
    x0, y0, x1, y1 = kutu
    k = 4.0                                            # kaba arama icin kucultme
    tg, kg = _gri(taban), _gri(kare)
    sab = Image.fromarray(tg[y0:y1, x0:x1].astype(np.float32))
    hed_k = np.asarray(Image.fromarray(kg.astype(np.float32)).resize(
        (int(kg.shape[1] / k), int(kg.shape[0] / k)), Image.BILINEAR))
    en_iyi = (-2.0, 1.0, 0, 0)
    for s in np.arange(0.7, 1.45, 0.02):
        w, h = int((x1 - x0) * s / k), int((y1 - y0) * s / k)
        if w < 8 or h < 8:
            continue
        sk = np.asarray(sab.resize((w, h), Image.BILINEAR))
        skor, x, y = _ncc(hed_k, sk)
        if skor > en_iyi[0]:
            en_iyi = (skor, s, x * k, y * k)
    _, s, xk, yk = en_iyi
    # inceltme: tam cozunurlukte kucuk aralikta
    pay = int(3 * k + 4)
    en_iyi2 = (-2.0, s, xk, yk)
    for s2 in np.arange(s - 0.02, s + 0.021, 0.005):
        w, h = int(round((x1 - x0) * s2)), int(round((y1 - y0) * s2))
        sk = np.asarray(sab.resize((w, h), Image.BILINEAR))
        bx0, by0 = max(int(xk) - pay, 0), max(int(yk) - pay, 0)
        bolge = kg[by0:int(yk) + h + pay, bx0:int(xk) + w + pay]
        skor, x, y = _ncc(bolge, sk)
        if skor > en_iyi2[0]:
            en_iyi2 = (skor, s2, bx0 + x, by0 + y)
    skor, s, ox, oy = en_iyi2
    # taban (bx, by) -> kare (ox + (bx - x0) * s, oy + (by - y0) * s)
    a = (s, 0, ox - x0 * s, 0, s, oy - y0 * s)
    h, w = taban.shape[:2]
    hizali = Image.fromarray(kare.astype(np.uint8)).transform((w, h), Image.AFFINE, a, Image.BICUBIC)
    return np.asarray(hizali).astype(np.float32), skor


def _maske(h, w, merkez, rx, ry, yumusak) -> np.ndarray:
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    e = np.sqrt(((xx - merkez[0]) / rx) ** 2 + ((yy - merkez[1]) / ry) ** 2)
    return (1 - fk._yumusak((e - 1 + yumusak) / yumusak))[..., None]


# ------------------------------------------------------------ hazirlik
@lru_cache(maxsize=2)
def _set(imza: tuple, cap_px: int):
    """Kareleri yukler, hizalar, siniflandirir; agiz x goz x kas hallerini kirpilmis olarak uretir."""
    yollar = [Path(p) for p, _ in imza]
    goruntuler = [np.asarray(Image.open(p).convert("RGB")).astype(np.float32) for p in yollar]

    roller = [_ad_rolu(p.name) for p in yollar]

    # 1) taban: adi 'kapali' olan; yoksa agiz acikligi olcusu en dusuk ve gozleri bulunabilen kare
    def kaba(img):
        try:
            n = fk.noktalari_bul(Image.fromarray(img.astype(np.uint8)))
        except FotoHatasi:
            return 9.0, None
        return _aciklik_olc(img, n.agiz, n.agiz_gen), n

    olcum = [kaba(g) for g in goruntuler]
    adli = [i for i, (r, k) in enumerate(roller) if r == 0.0 and olcum[i][1] is not None]
    adaylar = adli or [i for i, (a, n) in enumerate(olcum) if n is not None and not roller[i][1]]
    if not adaylar:
        raise FotoHatasi("Karelerde yüz bulunamadı.")
    ti = min(adaylar, key=lambda i: olcum[i][0])
    taban = goruntuler[ti]
    n = olcum[ti][1]
    ipd = math.hypot(n.sag_goz[0] - n.sol_goz[0], n.sag_goz[1] - n.sol_goz[1])
    if ipd < 20 or abs(n.sag_goz[1] - n.sol_goz[1]) > ipd * 0.2:
        raise FotoHatasi("Taban karede gözler güvenilir bulunamadı; ağzı kapalı, önden net bir kare ekleyin "
                         "(dosya adına 'kapali' yazın).")
    gy = (n.sol_goz[1] + n.sag_goz[1]) / 2
    mx, my, gen = n.agiz[0], n.agiz[1], n.agiz_gen
    # hizalama sablonu: kaslarin ustu - burun ucu, iki goz disi
    kutu = (int(n.sol_goz[0] - ipd * 0.75), int(gy - ipd * 0.55),
            int(n.sag_goz[0] + ipd * 0.75), int(my - gen * 0.55))
    H, W = taban.shape[:2]

    kareler = []
    for i, (yol, g) in enumerate(zip(yollar, goruntuler)):
        hizali, skor = (taban, 1.0) if i == ti else _hizala(taban, g, kutu)
        kareler.append(Kare(yol.name, hizali, 0.0, 0.0, skor))
    # agiz acikligi: tabana gore agiz bolgesindeki fark; goz: tabana gore goz bolgesindeki koyu piksel
    tg = _gri(taban)
    ag_kutu = (slice(int(my - gen * 0.2), int(my + gen * 0.45)), slice(int(mx - gen * 0.45), int(mx + gen * 0.45)))
    ten = float(np.median(tg[int(my - gen * 0.9):int(my - gen * 0.6), int(mx - gen * 0.3):int(mx + gen * 0.3)]))
    taban_goz = _goz_olc(taban, n.sol_goz, n.sag_goz, ipd, ten)
    for i, k in enumerate(kareler):
        r, kirp = roller[i]
        k.aciklik = r if r is not None else float(np.abs(_gri(k.rgb)[ag_kutu] - tg[ag_kutu]).mean() / ten * 4)
        k.goz_acik = 0.0 if kirp else _goz_olc(k.rgb, n.sol_goz, n.sag_goz, ipd, ten) / max(taban_goz, 1e-6)
    kareler[ti].aciklik = 0.0

    gecerli = [k for k in kareler if k.skor > 0.55]
    kapali_goz = sorted((k for k in gecerli if k.goz_acik < 0.35), key=lambda k: k.goz_acik)
    secilen = [kareler[ti]]
    for k in sorted(gecerli, key=lambda k: k.aciklik):
        if k is kareler[ti] or (roller[kareler.index(k)][1] and len(gecerli) > 2 and
                                any(not roller[j][1] and j != ti for j in range(len(kareler)))):
            # adi 'kirpma' olan kare agiz icin kullanilmaz (gozleri kapali; agzi diger karelerle karisir)
            continue
        if all(abs(k.aciklik - s.aciklik) > 0.02 for s in secilen):
            secilen.append(k)
    secilen.sort(key=lambda k: k.aciklik)

    # 2) birlestirme maskeleri (taban koordinatlarinda)
    m_agiz = _maske(H, W, (mx, my + gen * 0.32), gen * 0.95, gen * 0.92, 0.45)
    m_goz = np.maximum(_maske(H, W, n.sol_goz, ipd * 0.36, ipd * 0.27, 0.5),
                       _maske(H, W, n.sag_goz, ipd * 0.36, ipd * 0.27, 0.5))

    # 3) kadraj: fotograf karakteriyle ayni oranlar
    cx = (n.sol_goz[0] + n.sag_goz[0]) / 4 + mx / 2
    cy = gy / 2 + my / 2 + ipd * 0.5
    R = ipd * 2.85
    pay = R * 1.12
    kutu_k = (cx - pay, cy - pay, cx + pay, cy + pay)
    S = int(round(cap_px * 1.12 / 2)) * 2
    olcek = S / (2 * pay)
    gozler_k = tuple(((x - kutu_k[0]) * olcek, (y - kutu_k[1]) * olcek) for x, y in (n.sol_goz, n.sag_goz))

    def kirp(arr):
        im = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8)).convert("RGBA")
        return im.transform((S, S), Image.EXTENT, kutu_k, Image.BICUBIC, fillcolor=(0, 0, 0, 0))

    haller = {}
    for ai, ak in enumerate(secilen):
        agizli = taban * (1 - m_agiz) + ak.rgb * m_agiz if ak is not kareler[ti] else taban
        if kapali_goz:
            kapali = agizli * (1 - m_goz) + kapali_goz[0].rgb * m_goz
        else:
            kapali = None
        for kas in (0,):                  # kaslar oynamaz (gercek karelerde yapay duruyordu)
            acik_im = np.asarray(kirp(agizli)).astype(np.float32)
            if kas:
                acik_im = fk._kas_kaldir(acik_im, gozler_k, ipd * olcek)
            if kapali is not None:
                kap_im = np.asarray(kirp(kapali)).astype(np.float32)
                if kas:
                    kap_im = fk._kas_kaldir(kap_im, gozler_k, ipd * olcek)
            else:
                kap_im = fk._goz_kapat(acik_im, gozler_k, ipd * olcek)
            yari = acik_im * 0.45 + kap_im * 0.55
            for goz, arr in ((0, acik_im), (1, yari), (2, kap_im)):
                haller[(ai, goz, kas)] = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), "RGBA")
    bilgi = {
        "taban": kareler[ti].ad,
        "agiz": [(k.ad, round(k.aciklik, 3)) for k in secilen],
        "goz_kirpma": kapali_goz[0].ad if kapali_goz else "",
        "atlanan": [k.ad for k in kareler if k.skor <= 0.55],
        "aciklik": [k.aciklik for k in secilen],
    }
    return haller, S, bilgi


def _aciklik_olc(img: np.ndarray, merkez, gen: float) -> float:
    """Agiz acikligi: dudaklarin arasinda (agiz kutusunun orta seridi) dis (acik, dudaktan daha az kirmizi)
    ve agiz ici (koyu) piksel orani. Ten parlakligindan etkilenmemek icin esikler yuzun kendi tenine gore."""
    x0, x1 = int(merkez[0] - gen * 0.42), int(merkez[0] + gen * 0.42)
    y0, y1 = int(merkez[1] - gen * 0.18), int(merkez[1] + gen * 0.34)
    b = img[max(y0, 0):y1, max(x0, 0):x1]
    if b.size == 0:
        return 0.0
    Y = _gri(b)
    Cr = (b[..., 0] - Y) * 0.713 + 128
    ten = img[int(merkez[1] - gen * 0.9):int(merkez[1] - gen * 0.6), int(merkez[0] - gen * 0.3):int(merkez[0] + gen * 0.3)]
    tY = float(np.median(_gri(ten))) if ten.size else float(np.median(Y))
    tCr = float(np.median((ten[..., 0] - _gri(ten)) * 0.713 + 128)) if ten.size else float(np.median(Cr))
    dis = (Y > tY * 1.02) & (Cr < tCr - 4)            # tenden acik ve daha az kirmizi: dis
    koyu = Y < tY * 0.42                               # agiz ici
    return float((dis | koyu).mean())


def _goz_olc(img: np.ndarray, sol, sag, ipd: float, ten: float) -> float:
    """Goz kutularindaki cok koyu (iris / gozbebegi) piksel orani; kapali gozde belirgin dusuk."""
    toplam = []
    for ex, ey in (sol, sag):
        b = img[int(ey - ipd * 0.09):int(ey + ipd * 0.09), int(ex - ipd * 0.17):int(ex + ipd * 0.17)]
        if b.size:
            toplam.append(float((_gri(b) < ten * 0.38).mean()))
    return sum(toplam) / max(len(toplam), 1)


def _hazirla(cap_px: int):
    yollar = dosyalar()
    if len(yollar) < 2:
        raise FotoHatasi("KARAKTER_KARELER klasöründe en az 2 görsel olmalı (ağzı kapalı ve açık).")
    imza = tuple((str(p), p.stat().st_mtime) for p in yollar)
    return _set(imza, cap_px)


def bilgi() -> dict:
    return _hazirla(cap())[2]


# ------------------------------------------------------------ kare cizimi ve animasyon
def kare_ekran(d: Durum) -> Image.Image:
    c = cap()
    haller, S, _ = _hazirla(c)
    adet = max(a for a, _, _ in haller) + 1
    goz = 2 if d.goz is True else int(d.goz)
    kisi = haller[(max(0, min(adet - 1, d.agiz)), goz, 0)]
    if 0 <= d.agiz2 < adet and d.agiz2 != d.agiz and d.karisim > 0.01:
        # iki agiz hali arasinda yumusak gecis
        kisi = Image.blend(kisi, haller[(d.agiz2, goz, 0)], min(1.0, d.karisim))
    if abs(d.aci) > 0.05 or abs(d.dy) > 0.05 or abs(d.dx) > 0.05:
        kisi = kisi.rotate(d.aci, resample=Image.BICUBIC, center=(S / 2, S * 0.78), translate=(d.dx, d.dy))
    o = (S - c) // 2
    kisi = kisi.crop((o, o, o + c, o + c))
    maske, golge, halka, _ = fk._cerceve(c, None)
    ic = Image.new("RGBA", (c, c), (236, 240, 245, 255))
    ic.alpha_composite(kisi)
    ic.putalpha(maske)
    ic.alpha_composite(halka)
    tuval = golge.copy()
    tuval.alpha_composite(ic, (fk.GOLGE, fk.GOLGE))
    return tuval


def animasyon(halleri: list[str], siddet: list[float], sahne_baslari: list[float],
              cumle_baslari: list[float]):
    """Bas ve goz hareketleri fotograf karakteriyle ayni (kaslar oynamaz). Agiz konusmanin genelinde
    yarim acik; ses zarfi KARAKTER_AGIZ_ACIK_ESIK'i asan vurgulu hecelerde acik / genis hal kullanilir; her hal en az KARAKTER_AGIZ_MIN_MS ekranda kalir ve haller arasinda
    birkac karelik yumusak gecis yapilir (agiz telas etmez)."""
    import random

    _, _, b = _hazirla(cap())
    acikliklar = b["aciklik"]
    en_acik = max(acikliklar[-1], 1e-3)
    oranlar = [a / en_acik for a in acikliklar]          # 0 (taban) ... 1 (en acik)
    rnd = random.Random(11)
    en_az = max(2, round(config.KARAKTER_AGIZ_MIN_MS * FPS / 1000))   # bir hal en az bu kadar kare
    gecis = max(1, round(config.KARAKTER_AGIZ_GECIS_MS * FPS / 1000))  # gecis suresi (kare)

    esik = config.KARAKTER_AGIZ_ACIK_ESIK
    acik_haller = list(range(2, len(oranlar)))              # yarimdan daha acik haller (acik, genis...)

    def hal_sec(hedef: float, degisken: int) -> int:
        """Konusmanin genelinde yarim acik (1. hal); yalnizca vurgulu / guclu hecelerde daha acik haller."""
        if hedef < 0.14:
            return 0
        if hedef < esik or not acik_haller:
            return 1 if len(oranlar) > 1 else 0
        return acik_haller[degisken % len(acik_haller)]     # acik ve genis donusumlu

    zarf, simdiki, onceki, tutma, gecen = 0.0, 0, 0, 99, 99
    degisken = 0
    for i, d in enumerate(fk.animasyon(halleri, siddet, sahne_baslari, cumle_baslari)):
        s = siddet[i] if i < len(siddet) else 0.0
        hedef_s = 0.0 if s < 0.08 else min(1.0, (s - 0.08) / 0.72)
        zarf += (hedef_s - zarf) * (0.4 if hedef_s > zarf else 0.25)   # yavas acilip yavas kapanir
        if simdiki == 0 and zarf >= 0.14:
            degisken = rnd.randint(0, 1)                    # yeni hece
        aday = hal_sec(zarf, degisken)
        tutma += 1
        gecen += 1
        sessizlik = aday == 0 and zarf < 0.08
        if aday != simdiki and (tutma >= en_az or (sessizlik and tutma >= 2)):
            onceki, simdiki, tutma, gecen = simdiki, aday, 0, 0
        karisim = 0.0
        if gecen < gecis:
            karisim = 1 - (gecen + 1) / (gecis + 1)         # onceki halin agirligi azalir
        yield Durum(agiz=simdiki, goz=d.goz, aci=d.aci, dy=d.dy, kas=0, dx=d.dx,
                    agiz2=onceki if karisim > 0 else -1, karisim=round(karisim, 2))


def onizleme() -> Image.Image:
    haller, _, b = _hazirla(cap())
    adet = len(b["aciklik"])
    kareler = [kare_ekran(Durum(a, 0, 0, 0)) for a in range(adet)] + [kare_ekran(Durum(0, 2, 0, 0))]
    w, h = kareler[0].size
    tuval = Image.new("RGBA", (w * len(kareler), h), (255, 255, 255, 0))
    for i, k in enumerate(kareler):
        tuval.alpha_composite(k, (i * w, 0))
    return tuval
