#!/usr/bin/env python3
"""
Pipeline Step 01 – Acquire GSMaP Rainfall via Google Earth Engine
==================================================================
Mengambil data curah hujan per jam dari JAXA/GPM_L3/GSMaP/v8/operational
(band: hourlyPrecipRateGC) yang di-clip ke batas DAS Citarum Hulu.

Fitur utama:
  • Koneksi ke GEE (`ee.Initialize()`)
  • Clip grid curah hujan ke batas DAS Citarum (shapefile → ee.Geometry)
  • Hitung ambang batas curah hujan persentil ke-99 dari arsip historis
  • Ekspor grid hujan per jam (GeoTIFF) untuk satu tanggal kejadian banjir
  • CLI: `python 01_acquire_gee.py --event-id SIKLON-SENYAR-2025-11`

Dependensi: earthengine-api, pyyaml, numpy, geojson/fiona
"""

from __future__ import annotations

import argparse
import gc
import json
import logging
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import ee
import numpy as np
import yaml

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
CONFIG_PATH = PROJECT_ROOT / "config" / "settings.yaml"
DATA_DIR = PROJECT_ROOT / "data"
EVENT_META_DIR = DATA_DIR / "sample_event"
DAS_SHP_DIR = DATA_DIR / "DAS_Citarum"
OUTPUT_DIR = PROJECT_ROOT / "output"

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s – %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("01_acquire_gee")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
GSMAP_COLLECTION = "JAXA/GPM_L3/GSMaP/v8/operational"
GSMAP_BAND = "hourlyPrecipRateGC"
HISTORICAL_YEARS = 5          # tahun arsip untuk persentil
PERCENTILE = 99               # ambang batas curah hujan
TARGET_CRS = "EPSG:4326"
SCALE_M = 11132               # ~0.1° ≈ 11 km di ekuator (GSMaP native)
EXPORT_MAX_PIXELS = 1e9
POLL_INTERVAL_S = 30           # polling interval untuk GEE Task


# ═══════════════════════════════════════════════════════════════════════════
# Helper: load config
# ═══════════════════════════════════════════════════════════════════════════
def load_config() -> dict:
    """Load settings.yaml."""
    with open(CONFIG_PATH, "r") as f:
        return yaml.safe_load(f)


def load_event_meta(event_id: str) -> dict:
    """Load event metadata JSON."""
    meta_path = EVENT_META_DIR / "event_meta.json"
    if not meta_path.exists():
        raise FileNotFoundError(f"Event metadata not found: {meta_path}")
    with open(meta_path, "r") as f:
        meta = json.load(f)
    if meta.get("event_id") != event_id:
        logger.warning(
            "event_id di file (%s) ≠ argumen CLI (%s), lanjutkan dengan meta file.",
            meta.get("event_id"),
            event_id,
        )
    return meta


# ═══════════════════════════════════════════════════════════════════════════
# Helper: DAS boundary → ee.Geometry
# ═══════════════════════════════════════════════════════════════════════════
def load_das_geometry() -> ee.Geometry:
    """
    Baca shapefile DAS Citarum dan konversi ke ee.Geometry.
    Menggunakan ogr2ogr internal untuk konversi SHP → GeoJSON.
    """
    try:
        import fiona
    except ImportError:
        # Fallback: pakai subprocess + ogr2ogr
        import subprocess
        import tempfile

        shp_path = DAS_SHP_DIR / "CitarumDAS.shp"
        tmp_geojson = Path(tempfile.mktemp(suffix=".geojson"))
        subprocess.run(
            [
                "ogr2ogr",
                "-f", "GeoJSON",
                str(tmp_geojson),
                str(shp_path),
            ],
            check=True,
            capture_output=True,
        )
        with open(tmp_geojson, "r") as f:
            gj = json.load(f)
        tmp_geojson.unlink(missing_ok=True)
    else:
        shp_path = DAS_SHP_DIR / "CitarumDAS.shp"
        with fiona.open(str(shp_path)) as src:
            feature = next(iter(src))
            gj = {
                "type": "FeatureCollection",
                "features": [dict(feature)],
            }

    # Ambil geometri dari feature pertama
    coords = gj["features"][0]["geometry"]
    return ee.Geometry(coords)


def load_das_bbox(config: dict) -> ee.Geometry.Rectangle:
    """Fallback: bbox dari config jika shapefile gagal."""
    bbox = config["area_of_interest"]["bbox"]  # [W, S, E, N]
    return ee.Geometry.Rectangle(bbox)


# ═══════════════════════════════════════════════════════════════════════════
# GEE Initialisation
# ═══════════════════════════════════════════════════════════════════════════
def init_gee() -> None:
    """
    Inisialisasi Earth Engine.
    Urutan otentikasi:
      1. Service account (env var EE_SERVICE_ACCOUNT / EE_KEY_FILE)
      2. Application Default Credentials
      3. ee.Authenticate() interaktif
    """
    import os

    sa_email = os.environ.get("EE_SERVICE_ACCOUNT")
    sa_key = os.environ.get("EE_KEY_FILE")

    if sa_email and sa_key:
        credentials = ee.ServiceAccountCredentials(sa_email, sa_key)
        ee.Initialize(credentials)
        logger.info("GEE initialised (service account: %s)", sa_email)
    else:
        try:
            ee.Initialize(opt_url="https://earthengine-highvolume.googleapis.com")
            logger.info("GEE initialised (Application Default Credentials)")
        except Exception:
            logger.info("Memulai ee.Authenticate() interaktif …")
            ee.Authenticate()
            ee.Initialize()
            logger.info("GEE initialised (interaktif)")


# ═══════════════════════════════════════════════════════════════════════════
# Core: ambil GSMaP collection
# ═══════════════════════════════════════════════════════════════════════════
def get_gsmap_collection(
    date_start: str,
    date_end: str,
    geometry: ee.Geometry,
) -> ee.ImageCollection:
    """
    Ambil koleksi GSMaP yang di-filter berdasarkan tanggal dan geometri.
    Returns ee.ImageCollection clipped ke geometri DAS.
    """
    collection = (
        ee.ImageCollection(GSMAP_COLLECTION)
        .filterDate(date_start, date_end)
        .filterBounds(geometry)
        .select(GSMAP_BAND)
    )
    # Clip setiap image ke geometri DAS
    collection = collection.map(lambda img: img.clip(geometry).copyProperties(img, img.propertyNames()))
    return collection


# ═══════════════════════════════════════════════════════════════════════════
# Core: hitung persentil ke-99 dari arsip historis
# ═══════════════════════════════════════════════════════════════════════════
def compute_historical_percentile(
    geometry: ee.Geometry,
    reference_date: str,
    years: int = HISTORICAL_YEARS,
    percentile: int = PERCENTILE,
) -> dict[str, Any]:
    """
    Hitung persentil curah hujan dari arsip historis GSMaP.

    Menggunakan periode `years` tahun sebelum `reference_date`,
    hanya bulan yang sama (±1 bulan) untuk musiman yang serupa.

    Returns:
        dict dengan kunci:
          - threshold_mm_hr: ambang batas mm/jam (server-side → client)
          - percentile: persentil yang digunakan
          - period: rentang waktu arsip
    """
    ref = datetime.fromisoformat(reference_date.replace("Z", "+00:00"))
    month_center = ref.month

    # Rentang bulan: bulan_center ± 1
    months = [(month_center - 1) or 12, month_center, (month_center % 12) + 1]

    year_start = ref.year - years
    year_end = ref.year

    # Kumpulkan koleksi historis untuk bulan yang serupa
    historical = ee.ImageCollection([])

    for yr in range(year_start, year_end):
        for mo in months:
            d_start = f"{yr}-{mo:02d}-01"
            # Akhir bulan: awal bulan berikutnya
            if mo == 12:
                d_end = f"{yr + 1}-01-01"
            else:
                d_end = f"{yr}-{mo + 1:02d}-01"

            monthly = (
                ee.ImageCollection(GSMAP_COLLECTION)
                .filterDate(d_start, d_end)
                .filterBounds(geometry)
                .select(GSMAP_BAND)
            )
            historical = historical.merge(monthly)

    logger.info(
        "Arsip historis: %d–%d, bulan %s (%d tahun)",
        year_start, year_end, months, years,
    )

    # Hitung persentil ke-99 per piksel → reduce ke spatial mean
    pct_image = historical.reduce(ee.Reducer.percentile([percentile]))
    band_name = f"{GSMAP_BAND}_p{percentile}"

    mean_pct = pct_image.reduceRegion(
        reducer=ee.Reducer.mean(),
        geometry=geometry,
        scale=SCALE_M,
        maxPixels=EXPORT_MAX_PIXELS,
    )

    threshold_val = mean_pct.getInfo().get(band_name)

    result = {
        "threshold_mm_hr": threshold_val,
        "percentile": percentile,
        "period": f"{year_start}–{year_end - 1}",
        "months": months,
    }
    logger.info("Ambang batas P%d: %.2f mm/jam", percentile, threshold_val or 0)
    return result


# ═══════════════════════════════════════════════════════════════════════════
# Core: ekspor grid hujan per jam → GeoTIFF lokal
# ═══════════════════════════════════════════════════════════════════════════
def export_hourly_rainfall(
    geometry: ee.Geometry,
    date_start: str,
    date_end: str,
    output_dir: Path,
    description_prefix: str = "gsmap_hourly",
) -> list[Path]:
    """
    Ekspor setiap image GSMaP (per jam) sebagai GeoTIFF ke Google Drive,
    kemudian download otomatis via getDownloadURL (atau ke lokal via
    ee.batch jika pakai high-volume endpoint).

    Untuk prototipe ini kita gunakan `getDownloadURL` agar langsung download
    ke lokal tanpa perlu Google Drive setup.

    Returns:
        List path file GeoTIFF yang berhasil didownload.
    """
    output_dir.mkdir(parents=True, exist_ok=True)

    collection = get_gsmap_collection(date_start, date_end, geometry)

    # Dapatkan daftar image dari koleksi
    image_list = collection.toList(collection.size())
    n_images = collection.size().getInfo()
    logger.info("Jumlah image GSMaP untuk diekspor: %d", n_images)

    if n_images == 0:
        logger.warning("Tidak ada image GSMaP di rentang waktu %s – %s!", date_start, date_end)
        return []

    exported_files: list[Path] = []
    bbox_coords = geometry.bounds().getInfo()["coordinates"]

    for i in range(n_images):
        img = ee.Image(image_list.get(i))
        img_date = ee.Date(img.get("system:time_start")).format("yyyy-MM-dd_HH-mm").getInfo()

        filename = f"{description_prefix}_{img_date}.tif"
        out_path = output_dir / filename

        if out_path.exists():
            logger.info("  [%d/%d] Skip (exists): %s", i + 1, n_images, filename)
            exported_files.append(out_path)
            continue

        logger.info("  [%d/%d] Downloading: %s …", i + 1, n_images, filename)

        try:
            # Gunakan getDownloadURL untuk download langsung
            url = img.getDownloadURL({
                "name": description_prefix,
                "bands": [GSMAP_BAND],
                "region": geometry,
                "scale": SCALE_M,
                "crs": TARGET_CRS,
                "format": "GEO_TIFF",
                "filePerBand": False,
            })

            # Download file
            import urllib.request
            urllib.request.urlretrieve(url, str(out_path))

            exported_files.append(out_path)
            logger.info("  [%d/%d] OK: %s (%.1f KB)", i + 1, n_images, filename,
                        out_path.stat().st_size / 1024)
        except Exception as e:
            logger.error("  [%d/%d] GAGAL download %s: %s", i + 1, n_images, filename, e)

        # Bersihkan memori setiap 10 image
        if (i + 1) % 10 == 0:
            gc.collect()

    return exported_files


# ═══════════════════════════════════════════════════════════════════════════
# Core: batch export via ee.batch.Export (opsional, untuk dataset besar)
# ═══════════════════════════════════════════════════════════════════════════
def export_hourly_rainfall_drive(
    geometry: ee.Geometry,
    date_start: str,
    date_end: str,
    drive_folder: str = "IBF_GSMaP",
    description_prefix: str = "gsmap_hourly",
) -> list[str]:
    """
    Ekspor ke Google Drive via ee.batch.Export.image.toDrive.
    Gunakan ini jika dataset terlalu besar untuk getDownloadURL.

    Returns:
        List task ID yang telah di-submit.
    """
    collection = get_gsmap_collection(date_start, date_end, geometry)
    image_list = collection.toList(collection.size())
    n_images = collection.size().getInfo()
    logger.info("Batch export ke Drive: %d images → folder '%s'", n_images, drive_folder)

    task_ids: list[str] = []

    for i in range(n_images):
        img = ee.Image(image_list.get(i))
        img_date = ee.Date(img.get("system:time_start")).format("yyyyMMdd_HHmm").getInfo()
        desc = f"{description_prefix}_{img_date}"

        task = ee.batch.Export.image.toDrive(
            image=img.select(GSMAP_BAND).toFloat(),
            description=desc,
            folder=drive_folder,
            region=geometry,
            scale=SCALE_M,
            crs=TARGET_CRS,
            maxPixels=EXPORT_MAX_PIXELS,
            fileFormat="GeoTIFF",
        )
        task.start()
        task_ids.append(task.id)
        logger.info("  Task submitted: %s (id=%s)", desc, task.id)

    return task_ids


def wait_for_tasks(task_ids: list[str], timeout_min: int = 60) -> None:
    """Tunggu semua GEE tasks selesai."""
    logger.info("Menunggu %d task GEE selesai (timeout %d menit) …", len(task_ids), timeout_min)
    deadline = time.time() + timeout_min * 60

    while time.time() < deadline:
        statuses = {tid: ee.data.getTaskStatus(tid)[0] for tid in task_ids}
        completed = sum(1 for s in statuses.values() if s["state"] in ("COMPLETED", "FAILED", "CANCELLED"))
        failed = sum(1 for s in statuses.values() if s["state"] == "FAILED")

        logger.info("  Progress: %d/%d selesai (%d gagal)", completed, len(task_ids), failed)

        if completed == len(task_ids):
            if failed > 0:
                logger.warning("%d task gagal!", failed)
                for tid, s in statuses.items():
                    if s["state"] == "FAILED":
                        logger.error("  Task %s: %s", tid, s.get("error_message", "?"))
            else:
                logger.info("Semua task berhasil!")
            return

        time.sleep(POLL_INTERVAL_S)

    logger.error("Timeout! %d task belum selesai.", len(task_ids) - completed)


# ═══════════════════════════════════════════════════════════════════════════
# Convenience: generate summary JSON
# ═══════════════════════════════════════════════════════════════════════════
def save_acquisition_summary(
    event_id: str,
    event_meta: dict,
    threshold_info: dict,
    exported_files: list[Path],
    output_dir: Path,
) -> Path:
    """Simpan ringkasan akuisisi sebagai JSON."""
    summary = {
        "event_id": event_id,
        "event_name": event_meta.get("event_name"),
        "gsmap_collection": GSMAP_COLLECTION,
        "band": GSMAP_BAND,
        "date_start": event_meta.get("date_start"),
        "lead_time_hours": event_meta.get("lead_time_hours", 24),
        "threshold": threshold_info,
        "n_exported_files": len(exported_files),
        "exported_files": [str(f.name) for f in exported_files],
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    out_path = output_dir / f"acquisition_summary_{event_id}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)

    logger.info("Summary disimpan: %s", out_path)
    return out_path


# ═══════════════════════════════════════════════════════════════════════════
# Main
# ═══════════════════════════════════════════════════════════════════════════
def main(event_id: str) -> None:
    """Alur utama: init → load boundary → percentile → export."""
    logger.info("=" * 70)
    logger.info("Pipeline 01 – Acquire GSMaP Rainfall")
    logger.info("Event ID: %s", event_id)
    logger.info("=" * 70)

    # 1) Load konfigurasi
    config = load_config()
    event_meta = load_event_meta(event_id)
    logger.info("Event: %s", event_meta.get("event_name", "?"))

    # 2) Inisialisasi GEE
    init_gee()

    # 3) Load batas DAS Citarum
    try:
        das_geom = load_das_geometry()
        logger.info("Batas DAS Citarum dimuat dari shapefile.")
    except Exception as e:
        logger.warning("Gagal load shapefile (%s), fallback ke bbox config.", e)
        das_geom = load_das_bbox(config)

    # 4) Parse tanggal kejadian
    date_start_str = event_meta["date_start"]  # ISO format
    lead_hours = event_meta.get("lead_time_hours", 24)

    # Konversi ke format GEE (yyyy-MM-dd)
    dt_start = datetime.fromisoformat(date_start_str)
    dt_end = dt_start + timedelta(hours=lead_hours)

    gee_start = dt_start.strftime("%Y-%m-%d")
    gee_end = dt_end.strftime("%Y-%m-%d")

    logger.info("Rentang waktu: %s → %s (%d jam)", gee_start, gee_end, lead_hours)

    # 5) Hitung ambang batas persentil ke-99 historis
    logger.info("Menghitung ambang batas P%d dari arsip historis …", PERCENTILE)
    threshold_info = compute_historical_percentile(
        geometry=das_geom,
        reference_date=gee_start,
        years=HISTORICAL_YEARS,
        percentile=PERCENTILE,
    )

    # 6) Ekspor grid hujan per jam
    event_output_dir = OUTPUT_DIR / "rainfall" / event_id
    logger.info("Ekspor grid hujan ke: %s", event_output_dir)

    exported_files = export_hourly_rainfall(
        geometry=das_geom,
        date_start=gee_start,
        date_end=gee_end,
        output_dir=event_output_dir,
        description_prefix=f"gsmap_{event_id}",
    )
    logger.info("Total file diekspor: %d", len(exported_files))

    # 7) Simpan summary
    save_acquisition_summary(
        event_id=event_id,
        event_meta=event_meta,
        threshold_info=threshold_info,
        exported_files=exported_files,
        output_dir=event_output_dir,
    )

    # 8) Bersihkan memori
    gc.collect()
    logger.info("Pipeline 01 selesai. ✓")


# ═══════════════════════════════════════════════════════════════════════════
# CLI entry point
# ═══════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Pipeline 01 – Akuisisi data GSMaP dari Google Earth Engine",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Contoh:
  python 01_acquire_gee.py --event-id SIKLON-SENYAR-2025-11
  EE_SERVICE_ACCOUNT=sa@proj.iam.gserviceaccount.com \\
  EE_KEY_FILE=key.json python 01_acquire_gee.py --event-id SIKLON-SENYAR-2025-11
        """,
    )
    parser.add_argument(
        "--event-id",
        required=True,
        help="ID kejadian banjir (harus cocok dengan event_meta.json)",
    )
    parser.add_argument(
        "--export-drive",
        action="store_true",
        help="Ekspor via Google Drive (ee.batch) alih-alih download langsung",
    )
    parser.add_argument(
        "--wait-tasks",
        action="store_true",
        help="Tunggu task Google Drive selesai (hanya dengan --export-drive)",
    )

    args = parser.parse_args()

    try:
        main(args.event_id)
    except KeyboardInterrupt:
        logger.info("Dibatalkan oleh pengguna.")
        sys.exit(130)
    except Exception as exc:
        logger.exception("Pipeline 01 gagal: %s", exc)
        sys.exit(1)
    finally:
        gc.collect()
