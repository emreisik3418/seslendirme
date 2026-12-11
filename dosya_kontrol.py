"""Proje dosyalarinin birbiriyle uyumlu (ayni surumden) olup olmadigini kontrol eder.

Dosyalar tek tek kopyalandiginda biri eski kalirsa uygulama anlasilmaz bir hatayla cokmek
yerine hangi dosyanin guncellenmesi gerektigini soyler.
"""
import importlib
import importlib.util
import sys

# Uygulamanin ihtiyac duydugu Python paketleri: ice aktarma adi -> pip paket adi
GEREKLI_PAKETLER = {
    "dotenv": "python-dotenv", "httpx": "httpx", "docx": "python-docx", "pdfplumber": "pdfplumber",
    "PIL": "Pillow", "imageio_ffmpeg": "imageio-ffmpeg", "truststore": "truststore",
}

# Kodun kullandigi tum config ayarlari
GEREKLI_AYARLAR = """
CIKTI_KLASORU IZLE_ARALIK IZLE_BEKLEME IZLE_HEDEF_KLASORU IZLE_KLASORU IZLE_KURALLAR IZLE_SRT
KARAKTER_KLASORU KURALLAR_DOSYASI LLM_APP_NAME LLM_PARALEL LLM_TIMEOUT LLM_TOKEN LLM_URL
PROJE_KLASORU TTS_BEKLEME TTS_KEY TTS_LANG TTS_LEXICON TTS_OUTPUT_FORMAT TTS_RETRY TTS_TIMEOUT
TTS_URL TTS_VOICE UYARILAR VERIFY_SSL VIDEO_ACCENT VIDEO_ALTYAZI VIDEO_BG VIDEO_BG2 VIDEO_FFMPEG
VIDEO_FONT VIDEO_FONT_BOLD VIDEO_KARAKTER VIDEO_KARAKTER_BOYUT VIDEO_KARAKTER_TIPI
QLIK_URL QLIK_KUTUPHANE QLIK_KIMLIK QLIK_DOSYA_ADI QLIK_TARIHSIZ QLIK_NOTLAR QLIK_YUKLENECEKLER QLIK_SES_FORMATI KARAKTER_FOTO KARAKTER_FOTO_NOKTALAR KARAKTER_FOTO_ZEMIN IZLE_QLIK_PDF QLIK_PDF_DOSYA_ADI TTS_PROXY TTS_USER_AGENT KARAKTER_KARELER KARAKTER_AGIZ_HECE_MS KARAKTER_AGIZ_ACIK_MS KARAKTER_AGIZ_GECIS_MS KARAKTER_AGIZ_ACIK_ESIK IZLE_QLIK ORIJINAL_SSLCONTEXT ssl_dogrulama VIDEO_LOGO VIDEO_LOGO_ZEMIN VIDEO_SAYFA_NO VIDEO_SUNUM VIDEO_PDF_TAM_EKRAN VIDEO_ALTYAZI_STIL VIDEO_ILERLEME
""".split()

# Modul -> icinde bulunmasi gereken isimler
GEREKLI_MODULLER = {
    "services.document_reader": ["metin_cikar", "sayfa_dosyasi_oku", "sayfalara_esle", "word_sayfa_metinleri"],
    "services.llm_client": ["LLMHatasi", "formatla", "sayfalari_formatla"],
    "services.pdf_pages": ["sayfa_gorseli", "sayfa_metinleri"],
    "services.pdf_kartlar": ["sayfa_duzeni"],
    "services.ssml_tools": ["etiketsiz", "ssml_onar", "bolumlere_ayir"],
    "services.tts_client": ["TTSHatasi", "dosya_uzantisi", "seslendir"],
    "services.karakter": ["sprite_seti", "agiz_halleri", "ses_siddeti", "konum"],
    "services.figur": ["animasyon", "kare", "kare_ekran", "boyut", "sag_alan", "konum"],
    "services.video_builder": ["VideoHatasi", "pdf_videosu_olustur", "video_olustur", "SAG_BOSLUK",
                               "kullanilabilir_karakterler", "karakter_tipi"],
    "services.qlik_yukleyici": ["tanimli_mi", "baglanti_testi", "video_yukle", "QlikHatasi", "yukleme_adi", "temiz_ad", "tarihsiz_ad", "dosyalari_yukle", "ses_cikar", "pdf_yukle", "dogrudan_pdf_adi", "icerik_listesi"],
    "services.maya": ["animasyon", "kare_ekran", "boyut", "sag_alan", "konum"],
    "services.foto_karakter": ["animasyon", "kare_ekran", "boyut", "sag_alan", "konum", "onizleme", "FotoHatasi",
                               "_kas_kaldir", "_cerceve"],
    "services.kare_karakter": ["animasyon", "kare_ekran", "boyut", "sag_alan", "konum", "onizleme", "bilgi"],
    "services.sunum_cizim": ["sunum_slayti", "SunumCizici"],
}


def eksik_paketler() -> list[str]:
    """Calisan Python'da kurulu olmayan paketlerin pip adlari."""
    return [pip_adi for modul, pip_adi in GEREKLI_PAKETLER.items() if importlib.util.find_spec(modul) is None]


def paket_mesaji(eksik: list[str]) -> str:
    return (f"Bu Python'da gerekli paketler kurulu değil: {', '.join(eksik)}\n"
            f"Çalışan Python: {sys.executable}\n"
            "Paketler başka bir Python'a veya kullanıcı profilinize kurulmuş olabilir (bat dosyası zamanlayıcı / "
            "app launcher / hizmet ile başlatıldığında kullanıcı profili yüklenmez). Çözüm: proje klasöründe "
            "kurulum.bat'ı bir kez çalıştırın; paketler proje içindeki .venv klasörüne kurulur ve bat dosyaları "
            f"onu kullanır. Alternatif: \"{sys.executable}\" -m pip install -r requirements.txt")


def kontrol() -> tuple[str, list[str], str]:
    """Doner: (baslik, sorunlar, cozum). Sorun yoksa sorunlar bos liste."""
    eksik = eksik_paketler()
    if eksik:
        return "Python paketleri eksik", [paket_mesaji(eksik)], ""
    sorunlar = eksikleri_bul()
    return "Dosyalar güncel değil", sorunlar, MESAJ


def eksikleri_bul() -> list[str]:
    sorunlar = []
    try:
        import config
    except Exception as e:
        return [f"config.py yüklenemedi: {e}"]
    eksik = [a for a in GEREKLI_AYARLAR if not hasattr(config, a)]
    if eksik:
        sorunlar.append(f"config.py güncel değil (eksik ayar: {', '.join(eksik[:5])}"
                        f"{' ...' if len(eksik) > 5 else ''})")
    for modul, isimler in GEREKLI_MODULLER.items():
        dosya = modul.replace(".", "/") + ".py"
        try:
            m = importlib.import_module(modul)
        except ModuleNotFoundError as e:
            if e.name == modul:
                sorunlar.append(f"{dosya} bulunamadı (yeni dosya, repodan alın)")
            else:
                sorunlar.append(f"{dosya} yüklenemedi: {e}")
            continue
        except Exception as e:
            sorunlar.append(f"{dosya} yüklenemedi: {type(e).__name__}: {e}")
            continue
        eksik = [i for i in isimler if not hasattr(m, i)]
        if eksik:
            sorunlar.append(f"{dosya} güncel değil (eksik: {', '.join(eksik)})")
    return sorunlar


MESAJ = ("Bazı proje dosyaları birbiriyle uyumsuz; büyük ihtimalle biri eski kaldı. "
         "En kolayı repodan tüm projeyi indirip (Code → Download ZIP) .env dosyanızı koruyarak üzerine "
         "kopyalamak. Ardından uygulamayı Ctrl+C ile durdurup yeniden başlatın.")


if __name__ == "__main__":
    baslik, sorunlar, cozum = kontrol()
    if sorunlar:
        print(baslik + ":\n" + "\n".join(f"  - {x}" for x in sorunlar) + (f"\n\n{cozum}" if cozum else ""))
        sys.exit(1)
    print(f"Tüm paketler ve dosyalar uyumlu. Python: {sys.executable}")
