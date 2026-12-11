"""
DocVoice klasor izleyici: klasore dusen PDF'leri otomatik olarak videoya cevirir.

Calistirma:
    python izleyici.py              surekli izler (durdurmak icin Ctrl + C)
    python izleyici.py --bir-kez    klasordeki mevcut PDF'leri isler ve cikar

Ayarlar (.env):
    IZLE_KLASORU        yeni PDF'lerin dusecegi klasor
    IZLE_HEDEF_KLASORU  videolarin aktarilacagi klasor
    IZLE_ARALIK         kontrol araligi (sn, varsayilan 10)
    VIDEO_SUNUM / VIDEO_ALTYAZI  arayuzdeki secenekler gibi

Izlenen klasorde olusan alt klasorler:
    isleniyor/   o an islenen PDF
    islenen/     basariyla videoya cevrilen PDF'ler
    hatali/      islenemeyen PDF'ler (yaninda .hata.txt aciklamasi)

Sayfa metinleri Word'den: PDF ile ayni adli bir .docx konursa (rapor.pdf + rapor.docx) sayfa
metinleri PDF yerine Word'den alinir. Word'de her sayfanin metninden once "Sayfa 1", "Sayfa 2"...
satiri olmali. Word dosyasini PDF'ten once (veya ayni anda) kopyalayin.
PDF adinin basinda tarih varsa (NPrinting: 20261028_APK_Rapor.pdf) tarihsiz ad da eslesir:
APK_Rapor.docx sabit sablon sayilir ve klasorde kalir; 20261028_APK_Rapor.docx PDF ile birlikte tasinir.
"""
import argparse
import fnmatch
import hashlib
import json
import logging
import shutil
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

from dosya_kontrol import kontrol

_baslik, _sorunlar, _cozum = kontrol()
if _sorunlar:
    print(f"{_baslik}:\n" + "\n".join(f"  - {s}" for s in _sorunlar) + (f"\n\n{_cozum}" if _cozum else ""))
    sys.exit(1)

import config  # noqa: E402
from services.document_reader import sayfalara_esle, word_sayfa_metinleri
from services import qlik_yukleyici
from services.llm_client import LLMHatasi, sayfalari_formatla
from services.pdf_pages import sayfa_metinleri
from services.ssml_tools import ssml_onar
from services.tts_client import TTSHatasi
from services.video_builder import VideoHatasi, pdf_videosu_olustur

ISLENIYOR, ISLENEN, HATALI = "isleniyor", "islenen", "hatali"
log = logging.getLogger("docvoice.izleyici")


# ------------------------------------------------------------------ kurulum
def _log_ayarla():
    klasor = config.PROJE_KLASORU / "logs"
    klasor.mkdir(exist_ok=True)
    bicim = logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    dosya = logging.FileHandler(klasor / "izleyici.log", encoding="utf-8")
    dosya.setFormatter(bicim)
    ekran = logging.StreamHandler(sys.stdout)
    ekran.setFormatter(bicim)
    log.handlers[:] = [dosya, ekran]
    log.setLevel(logging.INFO)


def _ayarlari_dogrula() -> list[str]:
    hatalar = []
    if not config.IZLE_KLASORU:
        hatalar.append("IZLE_KLASORU tanımlı değil (.env)")
    elif not config.IZLE_KLASORU.is_dir():
        hatalar.append(f"İzlenecek klasör bulunamadı: {config.IZLE_KLASORU}")
    if not config.IZLE_HEDEF_KLASORU:
        hatalar.append("IZLE_HEDEF_KLASORU tanımlı değil (.env)")
    if not config.LLM_URL:
        hatalar.append("LLM_URL tanımlı değil (.env)")
    if not config.TTS_URL:
        hatalar.append("TTS_URL tanımlı değil (.env)")
    if config.IZLE_QLIK and not qlik_yukleyici.tanimli_mi():
        hatalar.append("IZLE_QLIK açık ama QLIK_URL tanımlı değil (.env)")
    if config.IZLE_QLIK_PDF and not config.IZLE_QLIK:
        hatalar.append("IZLE_QLIK_PDF tanımlı ama IZLE_QLIK=false: doğrudan Qlik'e gidecek PDF'ler için "
                       "IZLE_QLIK=true yapın")
    if not _kurallar_dosyasi().exists():
        hatalar.append(f"Kural seti dosyası bulunamadı: {_kurallar_dosyasi()}")
    return hatalar + [u for u in config.UYARILAR if "IZLE" in u]


def _kurallar_dosyasi() -> Path:
    return config.IZLE_KURALLAR or config.KURALLAR_DOSYASI


# ----------------------------------------------------------------- yardimci
def _benzersiz(hedef: Path) -> Path:
    """Ayni adda dosya varsa sonuna zaman damgasi ekler."""
    if not hedef.exists():
        return hedef
    return hedef.with_name(f"{hedef.stem}_{datetime.now():%Y%m%d_%H%M%S}{hedef.suffix}")


def _tasi(kaynak: Path, klasor: Path) -> Path:
    klasor.mkdir(parents=True, exist_ok=True)
    hedef = _benzersiz(klasor / kaynak.name)
    shutil.move(str(kaynak), str(hedef))
    return hedef


def _yeni_pdfler(klasor: Path) -> list[Path]:
    """Klasordeki PDF'ler: once dogrudan Qlik'e gidecekler (saniyeler surer, videoyu beklemesin),
    sonra videoya cevrilecekler; her grup gelis sirasina gore."""
    return sorted(
        (p for p in klasor.iterdir()
         if p.is_file() and p.suffix.lower() == ".pdf" and not p.name.startswith(("~$", "."))),
        key=lambda p: (not dogrudan_qlik_mi(p), p.stat().st_mtime),
    )


def _pdf_tamam_mi(yol: Path) -> bool:
    """Tam bir PDF dosyasi son kisminda %%EOF isareti tasir; yarim kopyada bu yoktur."""
    try:
        with open(yol, "rb") as f:
            f.seek(max(0, yol.stat().st_size - 2048))
            return b"%%EOF" in f.read()
    except OSError:
        return False


class KopyalamaTakibi:
    """Dosya hala kopyalaniyorsa islemeye baslama:
    - boyut IZLE_BEKLEME sn boyunca sabit kalmali
    - dosya %%EOF ile bitmeli (ag kopyalarinda duraksamalara karsi);
      10 dk boyunca tamamlanmazsa yine de islenir ve hata klasorune duser
    """
    AZAMI_BEKLEME = 600

    def __init__(self):
        self.gorulen: dict[Path, tuple[int, float]] = {}
        self.ilk_gorulme: dict[Path, float] = {}

    def hazir_mi(self, yol: Path) -> bool:
        try:
            boyut = yol.stat().st_size
        except OSError:
            return False
        simdi = time.monotonic()
        self.ilk_gorulme.setdefault(yol, simdi)
        onceki = self.gorulen.get(yol)
        if onceki is None or onceki[0] != boyut or boyut == 0:
            self.gorulen[yol] = (boyut, simdi)
            return False
        if simdi - onceki[1] < config.IZLE_BEKLEME:
            return False
        if not _pdf_tamam_mi(yol) and simdi - self.ilk_gorulme[yol] < self.AZAMI_BEKLEME:
            return False
        try:   # Windows'ta baska program dosyayi aciksa yeniden adlandirma basarisiz olur
            yol.rename(yol)
        except OSError:
            return False
        self.gorulen.pop(yol, None)
        self.ilk_gorulme.pop(yol, None)
        return True


def _llm_onbellekli(kurallar: str, metinler: list[str]) -> list[str]:
    """Ayni PDF tekrar islenirse (hata sonrasi gibi) LLM sonuclarini yeniden istemez."""
    anahtar = hashlib.sha256(json.dumps([kurallar, metinler], ensure_ascii=False).encode()).hexdigest()
    dosya = config.CIKTI_KLASORU / ".llm_cache" / f"{anahtar}.json"
    if dosya.exists():
        log.info("  LLM sonuçları önbellekten alındı")
        return json.loads(dosya.read_text(encoding="utf-8"))

    def ilerleme(biten, toplam):
        log.info(f"  LLM: {biten} / {toplam} sayfa hazır")

    sonuc = sayfalari_formatla(kurallar, metinler, ilerleme=ilerleme)
    dosya.parent.mkdir(parents=True, exist_ok=True)
    dosya.write_text(json.dumps(sonuc, ensure_ascii=False), encoding="utf-8")
    return sonuc


# --------------------------------------------------------------- isleme
# Dosya adinin basindaki tarihi (NPrinting vb.) atar: '20261028_APK_Rapor' -> 'APK_Rapor'
tarihsiz_ad = qlik_yukleyici.tarihsiz_ad


def _esli_word(pdf: Path) -> tuple[Path | None, bool]:
    """PDF'in Word esini bulur. Doner: (word_yolu, sabit_mi)

    - Ayni ad (20261028_APK_Rapor.pdf + 20261028_APK_Rapor.docx): o gune ozel, PDF ile birlikte tasinir
    - Tarihsiz ad (20261028_APK_Rapor.pdf + APK_Rapor.docx): sabit sablon, klasorde kalir
    """
    adaylar = [p for p in pdf.parent.iterdir()
               if p.is_file() and p.suffix.lower() == ".docx" and not p.name.startswith(("~$", "."))]
    tam = next((p for p in adaylar if p.stem.lower() == pdf.stem.lower()), None)
    kok = tarihsiz_ad(pdf.stem).lower()
    sabit = next((p for p in adaylar if p.stem.lower() == kok and kok != pdf.stem.lower()), None)
    secilen = tam or sabit
    if secilen is None:
        return None, False
    if time.time() - secilen.stat().st_mtime < config.IZLE_BEKLEME:
        time.sleep(config.IZLE_BEKLEME)   # Word dosyayi henuz yaziyor olabilir
    return (secilen, secilen is not tam) if secilen.exists() else (None, False)


def pdf_isle(pdf_yolu: Path, word_yolu: Path | None = None) -> Path:
    """Tek bir PDF'i videoya cevirir, videoyu hedef klasore koyar. Doner: video yolu.
    word_yolu verilirse sayfa metinleri PDF yerine Word dosyasindan alinir."""
    baslangic = time.monotonic()
    veri = pdf_yolu.read_bytes()
    if word_yolu:
        sayfa_sayisi = len(sayfa_metinleri(veri))
        sayfalar, yontem = word_sayfa_metinleri(word_yolu.read_bytes())
        metinler, uyarilar = sayfalara_esle(sayfalar, sayfa_sayisi)
        log.info(f"  Sayfa metinleri Word'den: {word_yolu.name} "
                 f"({'Sayfa N satırlarına' if yontem == 'isaret' else 'sayfa sonlarına'} göre)")
        for u in uyarilar:
            log.warning(f"  {u}")
        if not any(m.strip() for m in metinler):
            raise VideoHatasi("Word dosyasından hiçbir sayfaya metin eşleşmedi. Her sayfanın metninden "
                              "önce ayrı bir satırda 'Sayfa 1', 'Sayfa 2' ... yazdığından emin olun.")
    else:
        metinler = sayfa_metinleri(veri)
        if not any(m.strip() for m in metinler):
            raise VideoHatasi("PDF'te okunabilir metin yok (taranmış belge olabilir). "
                              "Sayfa metinlerini aynı adlı bir Word dosyasıyla verebilirsiniz.")
    log.info(f"  {len(metinler)} sayfa, metin içeren: {sum(1 for m in metinler if m.strip())}")

    kurallar = _kurallar_dosyasi().read_text(encoding="utf-8")
    sayfa_ssml = []
    for i, ssml in enumerate(_llm_onbellekli(kurallar, metinler)):
        if ssml.strip():
            ssml, onarildi = ssml_onar(ssml)
            if onarildi:
                log.info(f"  Sayfa {i + 1}: hatalı SSML etiketleri düzeltildi")
        sayfa_ssml.append(ssml)

    son_adim = [""]

    def ilerleme(oran, mesaj):
        # Her mesaji degil, adim degisimlerini yaz
        adim = mesaj.split(":")[0]
        if adim != son_adim[0]:
            son_adim[0] = adim
            log.info(f"  {mesaj}")

    sonuc = pdf_videosu_olustur(veri, sayfa_ssml, ilerleme=ilerleme,
                                altyazi=config.VIDEO_ALTYAZI, sunum=config.VIDEO_SUNUM,
                                karakter=config.VIDEO_KARAKTER)

    hedef_klasor = config.IZLE_HEDEF_KLASORU
    hedef_klasor.mkdir(parents=True, exist_ok=True)
    video = _benzersiz(hedef_klasor / f"{pdf_yolu.stem}.mp4")
    shutil.move(str(sonuc.video), str(video))
    if config.IZLE_SRT:
        shutil.move(str(sonuc.altyazi), str(video.with_suffix(".srt")))
    else:
        sonuc.altyazi.unlink(missing_ok=True)

    sure = time.monotonic() - baslangic
    log.info(f"  Video: {video}  ({int(sonuc.sure // 60)} dk {int(sonuc.sure % 60)} sn, "
             f"işlem {int(sure // 60)} dk {int(sure % 60)} sn)")
    return video


# ------------------------------------------------------------- Qlik yukleme
BEKLIYOR = ".qlik_bekliyor"      # basarisiz yuklemelerin isaret dosyasi (videonun yaninda)
QLIK_TEKRAR_ARALIK = 300         # basarisiz yukleme en erken kac sn sonra tekrar denensin
QLIK_AZAMI_DENEME = 12


def _isaret_oku(isaret: Path) -> tuple[int, Path | None]:
    """Isaret dosyasi: 1. satir deneme sayisi, 2. tarih, 3. 'pdf=<yol>', sonrasi hata mesaji."""
    try:
        satirlar = isaret.read_text(encoding="utf-8").split("\n")
        sayi = int(satirlar[0])
    except (OSError, ValueError, IndexError):
        return 1, None
    pdf = next((Path(x[4:]) for x in satirlar[2:3] if x.startswith("pdf=") and x[4:]), None)
    return sayi, pdf


def _isaret_yaz(isaret: Path, pdf: Path | None, hata: Exception) -> int:
    sayi = _isaret_oku(isaret)[0] + 1 if isaret.exists() else 1
    isaret.write_text(f"{sayi}\n{datetime.now():%Y-%m-%d %H:%M:%S}\npdf={pdf or ''}\n{hata}\n",
                      encoding="utf-8")
    return sayi


def dogrudan_qlik_mi(pdf: Path) -> bool:
    """PDF videoya cevrilmeden dogrudan Qlik'e mi gidecek? (IZLE_QLIK_PDF kaliplari, tarih oneki yok sayilir)"""
    if not config.IZLE_QLIK_PDF:
        return False
    adlar = {pdf.name.casefold(), pdf.stem.casefold()}
    tarihsiz = tarihsiz_ad(pdf.stem)
    adlar |= {tarihsiz.casefold(), (tarihsiz + pdf.suffix).casefold()}
    for kalip in config.IZLE_QLIK_PDF:
        k = kalip.casefold()
        if any(c in k for c in "*?["):
            if any(fnmatch.fnmatchcase(a, k) for a in adlar):
                return True
        elif any(k in a for a in adlar):
            return True
    return False


def pdf_qlik_yukle(pdf: Path) -> bool:
    """Videosuz PDF'i Qlik'e yukler. Basarisizsa PDF'in yanina (islenen/) isaret birakir, sonra tekrar denenir."""
    isaret = pdf.with_name(pdf.name + BEKLIYOR)
    try:
        sonuc = qlik_yukleyici.pdf_yukle(pdf, kaynak_adi=pdf.name)
    except Exception as e:
        sayi = _isaret_yaz(isaret, pdf, e)
        log.error(f"  PDF Qlik'e yüklenemedi ({sayi}. deneme), sonra tekrar denenecek: {e}")
        return False
    isaret.unlink(missing_ok=True)
    log.info(f"  PDF Qlik'e yüklendi: {sonuc.adres}")
    return True


def _video_turleri() -> list[str] | None:
    """Videoyla birlikte gidecek dosyalar. Dogrudan yuklenen bir PDF varsa videonun kendi PDF'i gitmez."""
    if config.IZLE_QLIK_PDF:
        return [t for t in config.QLIK_YUKLENECEKLER if t != "pdf"]
    return None


def qlik_yukle(video: Path, pdf: Path | None = None) -> bool:
    """Videoyu (ve QLIK_YUKLENECEKLER'e gore PDF / ses / altyazi dosyalarini) Qlik'e yukler.
    Basarisizsa videonun yanina isaret dosyasi birakir (sonra tekrar denenir)."""
    isaret = video.with_name(video.name + BEKLIYOR)
    try:
        # Qlik'te hep ayni ad (tarih oneki atilmis PDF adi veya QLIK_DOSYA_ADI): eski dosyalar uzerine yazilir
        sonuc = qlik_yukleyici.dosyalari_yukle(video, video.with_suffix(".srt"), pdf=pdf,
                                              kaynak_adi=video.name, turler=_video_turleri())
    except Exception as e:   # QlikHatasi veya ses cikarma / dosya hatasi: sonra tekrar denenir
        sayi = _isaret_yaz(isaret, pdf, e)
        log.error(f"  Qlik'e yüklenemedi ({sayi}. deneme), sonra tekrar denenecek: {e}")
        return False
    isaret.unlink(missing_ok=True)
    for r in sonuc.yuklenenler:
        log.info(f"  Qlik'e yüklendi: {r.adres}")
    for a in sonuc.atlananlar:
        log.warning(f"  Qlik: {a}")
    return True


def bekleyen_yuklemeler():
    """Daha once basarisiz olan Qlik yuklemelerini belirli araliklarla yeniden dener."""
    if not config.IZLE_QLIK:
        return
    # videosuz yuklenen PDF'ler: isaret islenen/ klasorunde PDF'in yaninda
    islenen = config.IZLE_KLASORU / ISLENEN if config.IZLE_KLASORU else None
    if islenen and islenen.is_dir():
        for isaret in sorted(islenen.glob(f"*.pdf{BEKLIYOR}")):
            pdf = isaret.with_name(isaret.name[: -len(BEKLIYOR)])
            if not pdf.exists():
                isaret.unlink(missing_ok=True)
                continue
            sayi, _ = _isaret_oku(isaret)
            if sayi >= QLIK_AZAMI_DENEME or time.time() - isaret.stat().st_mtime < QLIK_TEKRAR_ARALIK:
                continue
            log.info(f"PDF Qlik yüklemesi yeniden deneniyor: {pdf.name}")
            pdf_qlik_yukle(pdf)
    hedef = config.IZLE_HEDEF_KLASORU
    if not (hedef and hedef.is_dir()):
        return
    for isaret in sorted(hedef.glob(f"*{BEKLIYOR}")):
        video = isaret.with_name(isaret.name[: -len(BEKLIYOR)])
        if not video.exists():
            isaret.unlink(missing_ok=True)
            continue
        sayi, pdf = _isaret_oku(isaret)
        if sayi >= QLIK_AZAMI_DENEME or time.time() - isaret.stat().st_mtime < QLIK_TEKRAR_ARALIK:
            continue
        log.info(f"Qlik yüklemesi yeniden deneniyor: {video.name}")
        qlik_yukle(video, pdf if pdf and pdf.exists() else None)


def bir_tur(klasor: Path, takip: KopyalamaTakibi) -> int:
    islenen = 0
    for pdf in _yeni_pdfler(klasor):
        if not takip.hazir_mi(pdf):
            continue
        if dogrudan_qlik_mi(pdf):
            # videoya cevrilmez: oldugu gibi Qlik'e yuklenir (QLIK_PDF_DOSYA_ADI / QLIK_DOSYA_ADI adiyla)
            if "pdf" in config.QLIK_YUKLENECEKLER:
                log.info(f"Yeni PDF (doğrudan Qlik'e): {pdf.name} -> {qlik_yukleyici.dogrudan_pdf_adi(pdf.name)}")
            else:
                log.info(f"Yeni PDF (videoya çevrilmez): {pdf.name}")
            try:
                islenen_pdf = _tasi(pdf, klasor / ISLENEN)
                if "pdf" in config.QLIK_YUKLENECEKLER:
                    pdf_qlik_yukle(islenen_pdf)
                else:
                    log.info("  PDF yüklemesi kapalı (QLIK_YUKLENECEKLER'de pdf yok): Qlik'e gönderilmedi")
                islenen += 1
            except Exception as e:
                log.error(f"  HATA: {e}")
            continue
        word, sabit = _esli_word(pdf)
        log.info(f"Yeni PDF: {pdf.name}" + (f" + {word.name}" + (" (sabit şablon)" if sabit else "")
                                             if word else ""))
        calisma = _tasi(pdf, klasor / ISLENIYOR)
        # Sabit sablon yerinde kalir (her gun kullanilir); o gune ozel Word PDF ile birlikte tasinir
        word_calisma = word if sabit else (_tasi(word, klasor / ISLENIYOR) if word else None)
        try:
            video = pdf_isle(calisma, word_calisma)
            islenen_pdf = _tasi(calisma, klasor / ISLENEN)
            if config.IZLE_QLIK:
                # basarisiz olsa da video hedef klasorde, PDF islenen/ klasorunde; sonra tekrar denenir
                qlik_yukle(video, islenen_pdf)
            if word_calisma and not sabit:
                _tasi(word_calisma, klasor / ISLENEN)
            islenen += 1
        except (LLMHatasi, TTSHatasi, VideoHatasi, ValueError) as e:
            _hata_kaydet(calisma, klasor, str(e), None if sabit else word_calisma)
        except Exception as e:   # beklenmeyen hata: izleyici durmasin
            _hata_kaydet(calisma, klasor, f"{e}\n\n{traceback.format_exc()}", None if sabit else word_calisma)
    return islenen


def _hata_kaydet(pdf: Path, klasor: Path, mesaj: str, word: Path | None = None):
    if word and word.exists():
        _tasi(word, klasor / HATALI)
    hedef = _tasi(pdf, klasor / HATALI)
    hedef.with_suffix(".hata.txt").write_text(
        f"{datetime.now():%Y-%m-%d %H:%M:%S}\n{pdf.name}\n\n{mesaj}\n\n"
        "Yeniden denemek için PDF'i (varsa aynı adlı Word dosyasıyla) ana klasöre geri taşıyın. "
        "Başarılı seslendirme ve LLM sonuçları önbellekte, tekrar istenmez.\n",
        encoding="utf-8",
    )
    log.error(f"  HATA: {mesaj.splitlines()[0]}  -> {HATALI}/{hedef.name}")


def _yarim_kalanlari_geri_al(klasor: Path):
    """Onceki calisma yarida kesildiyse (bilgisayar kapandi vb.) PDF'i yeniden kuyruga al."""
    yarim = klasor / ISLENIYOR
    if yarim.is_dir():
        for p in yarim.iterdir():
            if p.suffix.lower() in (".pdf", ".docx"):
                _tasi(p, klasor)
                log.info(f"Yarım kalan dosya yeniden kuyruğa alındı: {p.name}")


def main():
    ap = argparse.ArgumentParser(description="DocVoice klasör izleyici")
    ap.add_argument("--bir-kez", action="store_true", help="mevcut PDF'leri işle ve çık")
    args = ap.parse_args()

    _log_ayarla()
    hatalar = _ayarlari_dogrula()
    if hatalar:
        for h in hatalar:
            log.error(h)
        sys.exit(1)

    klasor = config.IZLE_KLASORU
    log.info("DocVoice izleyici başladı")
    log.info(f"  İzlenen klasör : {klasor}")
    log.info(f"  Hedef klasör   : {config.IZLE_HEDEF_KLASORU}")
    log.info(f"  Kural seti     : {_kurallar_dosyasi()}")
    log.info(f"  Sunum görünümü : {'açık' if config.VIDEO_SUNUM else 'kapalı'} · "
             f"Altyazı: {'açık' if config.VIDEO_ALTYAZI else 'kapalı'} · "
             f"Karakter: {config.VIDEO_KARAKTER_TIPI if config.VIDEO_KARAKTER else 'kapalı'}")
    if config.IZLE_QLIK:
        log.info(f"  Qlik           : {config.QLIK_URL} · kütüphane {config.QLIK_KUTUPHANE}")
        turler = _video_turleri() or config.QLIK_YUKLENECEKLER
        log.info(f"  Videoyla giden : {', '.join(turler)}")
    if config.IZLE_QLIK_PDF:
        hedef = (qlik_yukleyici.dogrudan_pdf_adi("ornek.pdf") if "pdf" in config.QLIK_YUKLENECEKLER
                 else "gönderilmez (PDF yüklemesi kapalı)")
        log.info(f"  Doğrudan Qlik'e: adında {' / '.join(config.IZLE_QLIK_PDF)} geçen PDF'ler -> {hedef}")
    _yarim_kalanlari_geri_al(klasor)

    takip = KopyalamaTakibi()
    try:
        if args.bir_kez:
            # Kopyalama kontrolu icin dosyalari iki kez gormek gerekir
            bir_tur(klasor, takip)
            time.sleep(config.IZLE_BEKLEME + 0.5)
            n = bir_tur(klasor, takip)
            log.info(f"Tamamlandı ({n} PDF işlendi)")
            return
        log.info(f"Her {config.IZLE_ARALIK:g} sn'de bir kontrol ediliyor. Durdurmak için Ctrl + C")
        while True:
            try:
                bir_tur(klasor, takip)
                bekleyen_yuklemeler()
            except OSError as e:   # ag paylasimi gecici olarak erisilemez olabilir
                log.warning(f"Klasöre erişilemedi, tekrar denenecek: {e}")
            time.sleep(config.IZLE_ARALIK)
    except KeyboardInterrupt:
        log.info("İzleyici durduruldu")


if __name__ == "__main__":
    main()
