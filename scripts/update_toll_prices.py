#!/usr/bin/env python3
"""CarLog — Otomatik gişe fiyatı güncelleyici (resmî KGM PDF tabloları)."""
from __future__ import annotations
import argparse, hashlib, io, json, os, re, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path

def ensure_deps():
    try:
        import requests, pdfplumber  # noqa
    except ImportError:
        subprocess.run([sys.executable,"-m","pip","install",
                        "requests","beautifulsoup4","pdfplumber","-q"], check=True)
ensure_deps()
import requests
import pdfplumber

sys.path.insert(0, str(Path(__file__).resolve().parent))
import toll_matrix_extract as matrix_extract

HEADERS = {"User-Agent": "Mozilla/5.0 (CarLogBot/2.0)"}
TODAY   = date.today().isoformat()
YEAR    = date.today().year

# This updater only owns these official sources. A missing one is unsafe: it
# would otherwise publish a mixture of fresh and stale tariffs as a success.
EXPECTED_FIXED_POINT_IDS = {
    "15_temmuz_sehitler_koprusu", "fatih_sultan_mehmet_koprusu",
    "yavuz_sultan_selim_koprusu", "osmangazi_koprusu", "1915_canakkale_koprusu",
}
EXPECTED_CORRIDOR_IDS = {
    "kmo_anadolu_kurtkoy_akyazi", "kmo_avrupa_kinali_odayeri", "ankara_nigde_o21",
    "malkara_canakkale_1915", "aydin_denizli", "izmir_aydin_o31", "izmir_cesme_o32",
}
BRIDGE_PDF_URL = (
    "https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/"
    f"OtoyolKopruUcret/{YEAR}Gecis_Ucret/1-15Temmuz-FSM.pdf"
)
OFFICIAL_SOURCE_BY_ID = {
    "15_temmuz_sehitler_koprusu": BRIDGE_PDF_URL,
    "fatih_sultan_mehmet_koprusu": BRIDGE_PDF_URL,
}

# ── Yardımcı fonksiyonlar ────────────────────────────────────────────────────
def clean_cell(s) -> str:
    s = str(s or "").strip()
    s = re.sub(r"[​‌‍﻿\xa0​]", "", s)  # sıfır genişlik karakterler
    s = s.replace("₺", "").strip()
    return s

def cell_to_float(s: str) -> float | None:
    s = clean_cell(s)
    if not s: return None
    # Tüm boşlukları kaldır (₺ 1 .010,00 → 1.010,00)
    s = re.sub(r"\s+", "", s)
    # Türkçe format: 1.234,56 → 1234.56
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        v = float(s)
        return v if 5 <= v <= 100000 else None
    except:
        return None

# ── 1. PDF kaynakları ────────────────────────────────────────────────────────
PDF_SOURCES = [
    # Aynı resmî tarife iki Boğaz köprüsünde de uygulanıyor. Eski HTML
    # adresi 2026'da 404 vermeye başladığı için doğrudan KGM PDF'i kullanılır.
    {"kind":"fixedPoint","ids":["15_temmuz_sehitler_koprusu", "fatih_sultan_mehmet_koprusu"],
     "label":"15 Temmuz + FSM","extract":"bridge_current","urls":[
      BRIDGE_PDF_URL,
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR-1}Gecis_Ucret/1-15Temmuz-FSM.pdf"]},
    # Sabit nokta köprüler (tek fiyat sütunu)
    {"kind":"fixedPoint","id":"yavuz_sultan_selim_koprusu","label":"YSS",
     "extract":"simple","urls":[
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR}Gecis_Ucret/3-YSSKoprusu.pdf",
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR-1}Gecis_Ucret/3-YSSKoprusu.pdf"]},
    {"kind":"fixedPoint","id":"osmangazi_koprusu","label":"Osmangazi",
     "extract":"simple","urls":[
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR}Gecis_Ucret/2-Osmangazi.pdf",
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR-1}Gecis_Ucret/2-Osmangazi.pdf"]},
    {"kind":"fixedPoint","id":"1915_canakkale_koprusu","label":"1915 Çanakkale",
     "extract":"simple","urls":[
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR}Gecis_Ucret/4-1915Canakkale.pdf",
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR-1}Gecis_Ucret/4-1915Canakkale.pdf"]},
    # Koridor matris tabloları
    {"kind":"corridor","id":"kmo_anadolu_kurtkoy_akyazi","label":"KMO Anadolu",
     "extract":"matrix","urls":[
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR}Gecis_Ucret/15-KMOAnadoluKurtkoy-Akyazi.pdf",
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR-1}Gecis_Ucret/15-KMOAnadoluKurtkoy-Akyazi.pdf"]},
    {"kind":"corridor","id":"kmo_avrupa_kinali_odayeri","label":"KMO Avrupa",
     "extract":"matrix","urls":[
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR}Gecis_Ucret/14-KMOAvrupaKinali-Odayeri.pdf",
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR-1}Gecis_Ucret/14-KMOAvrupaKinali-Odayeri.pdf"]},
    {"kind":"corridor","id":"ankara_nigde_o21","label":"Ankara-Niğde O-21",
     "extract":"matrix","urls":[
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR}Gecis_Ucret/17-Ankara-Nigde.pdf",
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR-1}Gecis_Ucret/17-Ankara-Nigde.pdf"]},
    {"kind":"corridor","id":"malkara_canakkale_1915","label":"Malkara-Çanakkale",
     "extract":"matrix","urls":[
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR}Gecis_Ucret/18-Malkara-Canakkale.pdf",
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR-1}Gecis_Ucret/18-Malkara-Canakkale.pdf"]},
    {"kind":"corridor","id":"aydin_denizli","label":"Aydın-Denizli",
     "extract":"matrix","urls":[
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR}Gecis_Ucret/19-Aydin-Denizli.pdf",
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR-1}Gecis_Ucret/19-Aydin-Denizli.pdf"]},
    {"kind":"corridor","id":"izmir_aydin_o31","label":"İzmir-Aydın O-31",
     "extract":"matrix","urls":[
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR}Gecis_Ucret/7-Izmir-Aydin.pdf",
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR-1}Gecis_Ucret/7-Izmir-Aydin.pdf"]},
    {"kind":"corridor","id":"izmir_cesme_o32","label":"İzmir-Çeşme O-32",
     "extract":"matrix","urls":[
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR}Gecis_Ucret/6-Izmir-Cesme.pdf",
      f"https://www.kgm.gov.tr/SiteCollectionDocuments/KGMdocuments/Otoyollar/OtoyolKopruUcret/{YEAR-1}Gecis_Ucret/6-Izmir-Cesme.pdf"]},
]

CONNECT_TIMEOUT, READ_TIMEOUT, DOWNLOAD_DEADLINE = 15, 30, 90   # saniye


def _get_with_deadline(url: str, *, headers: dict, timeout) -> requests.Response:
    """`timeout` yalnızca iki paket arasını sınırlar; damla damla gelen dosya işi saatlerce
    tutabilir. Burada dosyanın TAMAMI için de üst sınır var."""
    started = time.monotonic()
    response = requests.get(url, headers=headers, timeout=timeout, stream=True)
    chunks = []
    for chunk in response.iter_content(64 * 1024):
        chunks.append(chunk)
        if time.monotonic() - started > DOWNLOAD_DEADLINE:
            response.close()
            raise requests.Timeout(f"{DOWNLOAD_DEADLINE} sn içinde inmedi")
    response._content = b"".join(chunks)
    return response


# url → içerik; None = o adreste dosya yok (4xx). Aynı PDF iki kez indirilmesin diye.
PDF_CACHE: dict[str, bytes | None] = {}


def download_pdf(
    urls: list[str],
    *,
    attempts: int = 3,
    getter=_get_with_deadline,
    sleeper=time.sleep,
    cache: dict[str, bytes | None] | None = None,
) -> bytes | None:
    """Adresleri sırayla dener. Sonraki (eski yıl) adrese YALNIZCA dosya yoksa geçilir:
    geçici bir bağlantı hatasında eski yıla düşmek, eski fiyatı "başarılı" diye yayınlardı."""
    for url in urls:
        if cache is not None and url in cache:
            if cache[url] is not None:
                return cache[url]
            continue
        missing = False
        for attempt in range(attempts):
            started = time.monotonic()
            try:
                r = getter(url, headers=HEADERS, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
                if r.status_code == 200 and len(r.content) > 2000 and r.content.startswith(b"%PDF"):
                    if cache is not None:
                        cache[url] = r.content
                    return r.content
                reason = f"HTTP {r.status_code}, {len(r.content)} bayt"
                if 400 <= r.status_code < 500 and r.status_code != 429:
                    missing = True
                    break
            except requests.RequestException as error:
                reason = f"{type(error).__name__}: {error}"
            print(f"  … deneme {attempt + 1}/{attempts} {time.monotonic() - started:.0f} sn: {reason[:200]}", flush=True)
            if attempt + 1 < attempts:
                sleeper(5 * 3 ** attempt)
        if not missing:
            return None
        if cache is not None:
            cache[url] = None
    return None


def tariff_urls(url: str) -> list[str]:
    """Kayıtlı adresin bu yılki klasörü, yoksa kayıtlı olanı."""
    current = re.sub(r"/\d{4}Gecis_Ucret/", f"/{YEAR}Gecis_Ucret/", url)
    return [current] if current == url else [current, url]


def prefetch(url_lists: list[list[str]]) -> None:
    """Bütün PDF'leri dörderli indirir. KGM zaman zaman çok yavaş; 14 ve 21 Aralık 2026'da
    dosyaları tek tek (ve iki kez) indirmek 15 dakikalık süreyi aştı."""
    started = time.monotonic()
    by_first: dict[str, list[str]] = {}
    for urls in url_lists:                       # aynı dosya hem özet hem matris için istenir
        if len(urls) > len(by_first.get(urls[0], [])):
            by_first[urls[0]] = urls
    unique = list(by_first.values())
    with ThreadPoolExecutor(max_workers=4) as pool:
        contents = list(pool.map(lambda urls: download_pdf(urls, cache=PDF_CACHE), unique))
    failed = [urls[0].rsplit("/", 1)[-1] for urls, content in zip(unique, contents) if not content]
    print(f"{len(unique) - len(failed)}/{len(unique)} PDF {time.monotonic() - started:.0f} sn'de indi", flush=True)
    if failed:
        raise RuntimeError(f"resmî PDF indirilemedi, hiçbir şey yayınlanmadı: {', '.join(failed)}")


# ── Depodaki resmî dosya kopyası ─────────────────────────────────────────────
#
# KGM, GitHub sunucularını (ve yurt dışının çoğunu) engelliyor: 23 Aralık 2026'da beş
# farklı sunucu türünün hiçbiri bağlanamadı. Dosyalar Türkiye'den `fetch_tariffs.py` ile
# indirilip `tarife-pdf/` içine konur; burada yalnızca okunur. Kopya eskirse uyarı çıkar.
STORE_DIR = "tarife-pdf"
STORE_MAX_AGE_DAYS = 7


def load_store(root: Path) -> float | None:
    """Kopyayı PDF_CACHE'e yükler, yaşını (gün) döndürür. Bozuk kopya hatadır, kopya yoksa None."""
    index_path = root / STORE_DIR / "kaynak.json"
    if not index_path.exists():
        return None
    index = json.loads(index_path.read_text(encoding="utf-8"))
    for url, entry in index["files"].items():
        if entry is None:
            PDF_CACHE[url] = None
            continue
        content = (root / STORE_DIR / entry["file"]).read_bytes()
        if hashlib.sha256(content).hexdigest() != entry["sha256"]:
            raise RuntimeError(f"depodaki kopya bozuk: {entry['file']}")
        PDF_CACHE[url] = content
    checked = datetime.fromisoformat(index["checkedAt"])
    return (datetime.now(timezone.utc) - checked).total_seconds() / 86400


def save_store(root: Path) -> list[str]:
    """PDF_CACHE'i kopyaya yazar; içeriği değişen dosyaların adını döndürür."""
    folder = root / STORE_DIR
    folder.mkdir(exist_ok=True)
    files: dict[str, dict | None] = {}
    changed = []
    for url, content in sorted(PDF_CACHE.items()):
        if content is None:
            files[url] = None
            continue
        year = re.search(r"/(\d{4})Gecis_Ucret/", url)
        name = f"{year.group(1) if year else 'tarife'}-{url.rsplit('/', 1)[-1]}"
        path = folder / name
        if not path.exists() or path.read_bytes() != content:
            path.write_bytes(content)
            changed.append(name)
        files[url] = {"file": name, "sha256": hashlib.sha256(content).hexdigest()}
    keep = {entry["file"] for entry in files.values() if entry}
    for stale in folder.glob("*.pdf"):
        if stale.name not in keep:
            stale.unlink()
    index = {"checkedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"), "files": files}
    (folder / "kaynak.json").write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return changed


def all_tariff_urls(root: Path) -> list[list[str]]:
    corridors = json.loads((root / "toll_matrix_tr_v1.json").read_text(encoding="utf-8")).get("corridors", [])
    return ([src["urls"] for src in PDF_SOURCES]
            + [tariff_urls(cor["officialSource"]) for cor in corridors if cor.get("officialSource")])


def resolved_url(urls: list[str]) -> str | None:
    return next((url for url in urls if PDF_CACHE.get(url) is not None), None)


def extract_price_rows(rows: list, *, highest_numeric: bool = False) -> dict | None:
    """Sınıf satırlarından fiyat çıkarır.

    KGM'nin 15 Temmuz/FSM PDF'inde güncel fiyatın yanında eski tarife/fark
    sütunu da bulunuyor. Güncel değer her satırdaki sayısal fiyatların en
    büyüğü; tek fiyat sütunlu PDF'lerde ise son hücre kullanılmaya devam eder.
    """
    prices: dict[str, float] = {}
    for row in rows:
        cells = [clean_cell(c) for c in row if c is not None]
        if len(cells) < 2: continue
        cls = cells[0]
        if not cls.isdigit() or not (1 <= int(cls) <= 6): continue
        values = [value for cell in cells[1:]
                  if (value := cell_to_float(cell)) is not None]
        if values:
            prices[cls] = max(values) if highest_numeric else values[-1]
    return prices if len(prices) >= 4 else None


def extract_simple(pdf_bytes: bytes) -> dict | None:
    """YSS, Osmangazi, 1915 gibi tek fiyat sütunlu köprüler."""
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            for table in (page.extract_tables() or []):
                if prices := extract_price_rows(table): return prices
    return None


def extract_bridge_current(pdf_bytes: bytes) -> dict | None:
    """15 Temmuz/FSM tablosunda güncel fiyatı eski yan sütundan ayırır."""
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            for table in (page.extract_tables() or []):
                if prices := extract_price_rows(table, highest_numeric=True):
                    return prices
    return None

def extract_matrix(pdf_bytes: bytes) -> dict | None:
    """Matris tabloları: her sınıf için max değer = tam geçiş fiyatı."""
    class_max: dict[str, float] = {}
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            for table in (page.extract_tables() or []):
                for row in table:
                    cells = [clean_cell(c) for c in row if c is not None]
                    # Çok satırlı hücreler (tüm sınıflar bir hücrede)
                    for i, cell_raw in enumerate(row or []):
                        c = clean_cell(cell_raw)
                        lines = c.split("\n")
                        classes = [l.strip() for l in lines
                                   if l.strip().isdigit() and 1 <= int(l.strip()) <= 6]
                        if len(classes) >= 4 and i + 1 < len(row or []):
                            plines = clean_cell(row[i+1]).split("\n")
                            for j, cl in enumerate(classes):
                                if j < len(plines):
                                    v = cell_to_float(plines[j])
                                    if v and (cl not in class_max or v > class_max[cl]):
                                        class_max[cl] = v
                    # Normal satır işleme
                    cls_idx = None
                    for i, c in enumerate(cells):
                        if c.isdigit() and 1 <= int(c) <= 6:
                            cls_idx = i; break
                    if cls_idx is None: continue
                    cls = cells[cls_idx]
                    vals = [v for c in cells[cls_idx+1:]
                            if (v := cell_to_float(c)) is not None]
                    if vals:
                        mv = max(vals)
                        if cls not in class_max or mv > class_max[cls]:
                            class_max[cls] = mv
    if len(class_max) < 4: return None
    if class_max.get("1", 0) > class_max.get("4", 99999): return None
    return {k: round(v, 2) for k, v in class_max.items()}

def scrape_pdfs() -> tuple[dict, dict]:
    fp, cor = {}, {}
    for src in PDF_SOURCES:
        print(f"PDF: {src['label']}...", flush=True)
        data = download_pdf(src["urls"], cache=PDF_CACHE)
        if not data:
            # Eksik kaynakla zaten hiçbir şey yayınlanmıyor; kalan dosyaları beklemenin anlamı yok.
            raise RuntimeError(f"{src['label']}: resmî PDF indirilemedi")
        fn = {
            "simple": extract_simple,
            "bridge_current": extract_bridge_current,
            "matrix": extract_matrix,
        }[src["extract"]]
        prices = fn(data)
        if prices:
            target_ids = src["ids"] if "ids" in src else [src["id"]]
            target = fp if src["kind"] == "fixedPoint" else cor
            for target_id in target_ids:
                target[target_id] = dict(prices)
                if target_id in OFFICIAL_SOURCE_BY_ID and (used := resolved_url(src["urls"])):
                    OFFICIAL_SOURCE_BY_ID[target_id] = used
                print(f"  ✅ {target_id}: {prices}")
        else:
            print("  ⚠️  Fiyat çıkarılamadı")
    return fp, cor

# ── 1b. İstasyon matrisi (gerçek hücreler) ──────────────────────────────────
#
# Eskiden yalnızca sınıf başına "tam geçiş" fiyatı (headline) güncelleniyordu; matris
# hücrelerine hiç dokunulmuyordu. 01/07/2026 zammında YİD otoyollarının hücreleri ~%18
# eski kaldı ve 1915 Çanakkale tablosu baştan yanlıştı. Artık HER koridorun hücreleri
# resmî PDF'ten yeniden üretiliyor.
#
# `gdh_anatolia_o4`: üç giriş satırının (Gebze OSB, Batı Hereke, Batı İzmit) çıkış sütunu
# yok; matriste yerleri olmadığı için atlanırlar. Tabloya yeni istasyon eklenirse hata verir.
MATRIX_TEXT_MODE = {"aydin_denizli"}          # tablo çıkarıcı yerine pdftotext satırları
MATRIX_O5 = "gebze_orhangazi_izmir_o5"        # iki kesimli, köprü gişeli özel düzen
MATRIX_O4 = "gdh_anatolia_o4"
O4_ROWS_WITHOUT_COLUMN = frozenset({"GEBZEORGSANBOLGELERI", "BATIHEREKE", "BATIIZMIT"})
# Yeniden üretilmiş bir matris, eldeki matrisle bu orandan fazla hücrede farklıysa
# yine de yazılır (zam/düzeltme meşrudur) ama sayısı çıktıya not edilir.
MIN_CELL_COVERAGE = 0.95


MATRIX_SOURCES: dict[str, str] = {}   # koridor → fiyatın gerçekten okunduğu adres


def scrape_matrices(matrix_path: Path) -> dict[str, dict]:
    """Her koridor için resmî PDF'ten tam matris üretir. Eksik/bozuk → hata (fail-closed)."""
    data = json.loads(matrix_path.read_text(encoding="utf-8"))
    result: dict[str, dict] = {}
    for corridor in data.get("corridors", []):
        cid = corridor["id"]
        url = corridor.get("officialSource")
        if not url:
            raise RuntimeError(f"{cid}: resmî kaynak adresi yok")
        print(f"Matris PDF: {cid}...", flush=True)
        urls = tariff_urls(url)
        pdf_bytes = download_pdf(urls, cache=PDF_CACHE)
        if not pdf_bytes:
            raise RuntimeError(f"{cid}: resmî PDF indirilemedi ({url})")
        stations = [(station["id"], station["name"]) for station in corridor["stations"]]
        station_ids = [station_id for station_id, _ in stations]
        if cid == MATRIX_O5:
            matrix = matrix_extract.extract_o5_matrix(pdf_bytes, station_ids)
        elif cid == MATRIX_O4:
            matrix = matrix_extract.extract_triangular_matrix(
                pdf_bytes, stations, rows_without_column=O4_ROWS_WITHOUT_COLUMN)
        else:
            matrix = matrix_extract.extract_corridor_matrix(
                pdf_bytes, stations, text_rows=cid in MATRIX_TEXT_MODE)
        cells = sum(len(row) for row in matrix.values())
        possible = len(station_ids) * (len(station_ids) - 1)
        existing = sum(len(row) for row in (corridor.get("matrix") or {}).values())
        # Bazı üçgen tablolar bir istasyonun giriş satırını hiç basmaz (ör. Pozantı Güney);
        # bu durumda kapsam eldeki matristen düşmemeli.
        if cells < possible * MIN_CELL_COVERAGE and cells < existing:
            raise RuntimeError(f"{cid}: matris eksik ({cells}/{possible} hücre, mevcut {existing})")
        matrix_extract.validate_matrix(cid, matrix)
        result[cid] = matrix
        if used := resolved_url(urls):
            MATRIX_SOURCES[cid] = used
        print(f"  ✅ {cid}: {cells} hücre")
    return result


def bump_version(version: str) -> str:
    match = re.match(r"^(\d{4})\.(\d+)(.*)$", version or "")
    if not match:
        return f"{YEAR}.1-matrix"
    return f"{match.group(1)}.{int(match.group(2)) + 1}{match.group(3)}"


def update_matrix_cells(path: Path, matrices: dict[str, dict]) -> bool:
    if not path.exists() or not matrices: return False
    with open(path, encoding="utf-8") as f: data = json.load(f)
    changed_ids: list[str] = []
    for corridor in data.get("corridors", []):
        cid = corridor.get("id", "")
        if cid in matrices and corridor.get("matrix") != matrices[cid]:
            corridor["matrix"] = matrices[cid]
            changed_ids.append(cid)
        if cid in matrices and cid in MATRIX_SOURCES:
            corridor["officialSource"] = MATRIX_SOURCES[cid]
    if not changed_ids:
        print(f"ℹ️  {path.name}: matris hücreleri değişmedi.")
        return False
    data["lastUpdated"] = TODAY
    data["version"] = bump_version(data.get("version", ""))
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    print(f"✅ {path.name}: {len(changed_ids)} koridorun hücreleri güncellendi: {', '.join(changed_ids)}")
    return True

# ── 2. JSON güncelleme ───────────────────────────────────────────────────────
def update_v3(path: Path, fp_prices: dict, cor_prices: dict) -> bool:
    if not path.exists(): return False
    with open(path, encoding="utf-8") as f: data = json.load(f)
    changed = False
    for fp in data.get("fixedPoints", []):
        fid = fp.get("id", "")
        if fid in fp_prices and fp.get("prices") != fp_prices[fid]:
            fp["prices"] = fp_prices[fid]; changed = True
        official_source = OFFICIAL_SOURCE_BY_ID.get(fid)
        if official_source and fp.get("officialSource") != official_source:
            fp["officialSource"] = official_source; changed = True
    for cor in data.get("corridors", []):
        cid = cor.get("id", "")
        if cid in cor_prices and cor.get("headlineFullTransitPrices") != cor_prices[cid]:
            cor["headlineFullTransitPrices"] = cor_prices[cid]; changed = True
    if changed:
        data["lastUpdated"] = TODAY
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)
        print(f"✅ {path.name} güncellendi.")
    else:
        print(f"ℹ️  {path.name} değişmedi.")
    return changed


def headlines_from_matrices(matrix_path: Path, matrices: dict[str, dict]) -> dict[str, dict]:
    """Ayrı özet kaynağı olmayan koridorların tam geçiş ücreti (ilk → son istasyon).

    Yedek dosyada O-4 2025 fiyatıyla (269 ₺), Menemen 205 ₺ ile kalmıştı.
    """
    result: dict[str, dict] = {}
    for corridor in json.loads(matrix_path.read_text(encoding="utf-8")).get("corridors", []):
        cid, stations = corridor["id"], corridor.get("stations") or []
        if cid in EXPECTED_CORRIDOR_IDS or cid not in matrices or len(stations) < 2:
            continue
        price = matrices[cid].get(stations[0]["id"], {}).get(stations[-1]["id"])
        if price:
            result[cid] = dict(price)
    return result


def update_existing_headlines(path: Path, headlines: dict[str, dict]) -> bool:
    """Yalnızca dosyada zaten özet ücreti olan koridorları günceller."""
    if not path.exists(): return False
    corridors = json.loads(path.read_text(encoding="utf-8")).get("corridors", [])
    present = {cor["id"] for cor in corridors if cor.get("headlineFullTransitPrices")}
    return update_v3(path, {}, {cid: price for cid, price in headlines.items() if cid in present})


def remove_zero_cost_matrix_edges(path: Path) -> bool:
    """Farklı istasyonlar arasındaki sıfır ücretli bozuk kenarları kaldırır.

    Sıfırı gerçek bir fiyat gibi yayınlamak ücretsiz geçiş gösterir. Kenarı
    kaldırmak daha güvenlidir: uygulama kesin olmayan durumda kendi tahmini
    geri dönüşünü kullanır ve semantik doğrulama sıfır fiyatı kabul etmez.
    """
    if not path.exists(): return False
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    removed: list[str] = []
    for corridor in data.get("corridors", []):
        matrix = corridor.get("matrix")
        if not isinstance(matrix, dict): continue
        for source_id, destinations in matrix.items():
            if not isinstance(destinations, dict): continue
            for destination_id, prices in list(destinations.items()):
                if source_id == destination_id or not isinstance(prices, dict) or not prices:
                    continue
                values = list(prices.values())
                if all(isinstance(value, (int, float)) and value == 0 for value in values):
                    del destinations[destination_id]
                    removed.append(f"{corridor.get('id')}:{source_id}->{destination_id}")
    if not removed: return False
    data["lastUpdated"] = TODAY
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    print(f"⚠️  {path.name}: {len(removed)} sıfır ücretli bozuk matris kenarı kaldırıldı.")
    return True

def require_complete_scrape(fixed_prices: dict, corridor_prices: dict) -> None:
    missing_fixed = sorted(EXPECTED_FIXED_POINT_IDS - set(fixed_prices))
    missing_corridors = sorted(EXPECTED_CORRIDOR_IDS - set(corridor_prices))
    if missing_fixed or missing_corridors:
        raise RuntimeError(
            "Incomplete official toll scrape; no data will be published. "
            f"missing fixed={missing_fixed}, corridors={missing_corridors}"
        )


def regenerate_manifest(root: Path) -> None:
    subprocess.run(
        [sys.executable, str(Path(__file__).with_name("update_pricing_manifest.py")), "--root", str(root)],
        check=True,
    )

def warn_if_outdated(store_age: float | None) -> None:
    """Eski veriyle sessizce "başarılı" deme."""
    problems = []
    if store_age is not None and store_age > STORE_MAX_AGE_DAYS:
        problems.append(f"Karayolları tarifesine {store_age:.0f} gündür bakılmadı; "
                        "zam gelmişse yayındaki gişe fiyatları eski olabilir")
    old = sorted(url.rsplit("/", 1)[-1] for url, content in PDF_CACHE.items()
                 if content is not None and f"/{YEAR}Gecis_Ucret/" not in url)
    if old:
        problems.append(f"KGM {YEAR} tarifesi bulunamadı, {len(old)} dosya eski yıldan okundu: {', '.join(old)}")
    if not problems:
        return
    message = "; ".join(problems)
    print(f"::warning::{message}", flush=True)
    if output := os.getenv("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"uyari={message}\n")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    parser.add_argument("--no-pdf", action="store_true")
    args = parser.parse_args()
    root = Path(args.root).resolve()

    if not args.no_pdf:
        store_age = load_store(root)
        if store_age is None:
            prefetch(all_tariff_urls(root))
        else:
            print(f"Depodaki resmî kopya kullanılıyor ({store_age:.1f} gün önce kontrol edildi)", flush=True)
            for url in (url for urls in all_tariff_urls(root) for url in urls):
                PDF_CACHE.setdefault(url, None)   # kopyada olmayanı ağda arama (yılbaşı: yeni klasör)
            missing = [urls[0] for urls in all_tariff_urls(root)
                       if resolved_url(urls) is None]
            if missing:
                raise RuntimeError(f"depodaki kopyada eksik dosya: {', '.join(sorted(set(missing)))}")
    else:
        store_age = None
    pdf_fp, pdf_cor = ({}, {}) if args.no_pdf else scrape_pdfs()

    require_complete_scrape(pdf_fp, pdf_cor)

    changed = update_v3(root / "tolls_v3_app_ready.json", pdf_fp, pdf_cor)
    # KRITIK: uygulama gişe fiyatlarını önce toll_matrix_tr_v1.json'dan okuyor
    # ("primary_toll_matrix") — bu dosya güncellenmezse app'te eski fiyat gösterilir.
    # Önceden sadece app_ready dosyası güncelleniyordu, matrix hiç dokunulmuyordu.
    matrix_path = root / "toll_matrix_tr_v1.json"
    changed = update_v3(matrix_path, pdf_fp, pdf_cor) or changed
    if not args.no_pdf:
        matrices = scrape_matrices(matrix_path)
        changed = update_matrix_cells(matrix_path, matrices) or changed
        changed = update_existing_headlines(
            root / "tolls_v3_app_ready.json", headlines_from_matrices(matrix_path, matrices)) or changed
    changed = remove_zero_cost_matrix_edges(matrix_path) or changed
    warn_if_outdated(store_age)
    if changed:
        regenerate_manifest(root)
    return 0

if __name__ == "__main__":
    sys.exit(main())
