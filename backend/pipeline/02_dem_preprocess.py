#!/usr/bin/env python3
"""
Pipeline Step 02 – DEM Pre-processing untuk Model Hidrologi RRI
================================================================
Pemrosesan DEM SRTM 30 m yang hemat memori (target ≤ 4 GB RAM):
  1. Clip DEM ke batas DAS Citarum Hulu
  2. Reproject ke EPSG:32748 (UTM 48S) via gdalwarp + kompresi LZW
  3. Fill sinks / pit removal (WhiteboxTools)
  4. D8 flow direction
  5. D8 flow accumulation (contributing area)
  6. Delineasi jaringan sungai (threshold-based)
  7. Output dalam format yang kompatibel dengan input RRI

CLI: python 02_dem_preprocess.py --event-id SIKLON-SENYAR-2025-11

Dependensi: GDAL (gdalwarp), WhiteboxTools (via whitebox), numpy, pyyaml
"""

from __future__ import annotations

import argparse
import gc
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional

import numpy as np
import yaml

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
CONFIG_PATH = PROJECT_ROOT / "config" / "settings.yaml"
DATA_DIR = PROJECT_ROOT / "data"
DEM_DIR = DATA_DIR / "DEM"
DAS_SHP_DIR = DATA_DIR / "DAS_Citarum"
OUTPUT_DIR = PROJECT_ROOT / "output"

# DEM sumber (Jawa Barat penuh)
DEM_SRC = DEM_DIR / "DEM SRTM 30M JAWA BARAT.tif"
DAS_SHP = DAS_SHP_DIR / "CitarumDAS.shp"

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s – %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("02_dem_preprocess")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
TARGET_CRS = "EPSG:32748"      # UTM Zone 48 South
GDAL_BLOCKSIZE = 256           # tile blocksize untuk kompresi LZW
STREAM_THRESHOLD = 500         # min contributing area (piksel) utk sungai
NODATA_VALUE = -9999.0
MAX_MEMORY_MB = 3072           # ~3 GB batas GDAL cache (sisa utk OS + python)


# ═══════════════════════════════════════════════════════════════════════════
# Helper: load config
# ═══════════════════════════════════════════════════════════════════════════
def load_config() -> dict:
    """Load settings.yaml."""
    with open(CONFIG_PATH, "r") as f:
        return yaml.safe_load(f)


def load_event_meta(event_id: str) -> dict:
    """Load event metadata JSON."""
    meta_path = DATA_DIR / "sample_event" / "event_meta.json"
    with open(meta_path, "r") as f:
        return json.load(f)


# ═══════════════════════════════════════════════════════════════════════════
# Step 1: Clip DEM ke batas DAS
# ═══════════════════════════════════════════════════════════════════════════
def clip_dem_to_das(
    dem_src: Path,
    shp_path: Path,
    output_path: Path,
) -> Path:
    """
    Clip DEM sumber ke batas DAS menggunakan gdalwarp -cutline.
    Tetap dalam CRS asli (EPSG:4326) dulu, reproject di langkah berikutnya.
    """
    logger.info("Clip DEM ke batas DAS: %s", shp_path.name)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        "gdalwarp",
        "-overwrite",
        "-cutline", str(shp_path),
        "-crop_to_cutline",
        "-dstnodata", str(NODATA_VALUE),
        # Kompresi LZW + tiled untuk hemat disk & RAM-friendly
        "-co", "COMPRESS=LZW",
        "-co", "TILED=YES",
        "-co", f"BLOCKXSIZE={GDAL_BLOCKSIZE}",
        "-co", f"BLOCKYSIZE={GDAL_BLOCKSIZE}",
        "-co", "BIGTIFF=IF_SAFER",
        # Batasi memori GDAL
        "-wm", str(MAX_MEMORY_MB),
        "-multi",
        str(dem_src),
        str(output_path),
    ]

    logger.info("  CMD: %s", " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True)

    if result.returncode != 0:
        logger.error("gdalwarp clip gagal:\n%s", result.stderr)
        raise RuntimeError(f"gdalwarp clip gagal (rc={result.returncode})")

    _log_raster_info(output_path)
    return output_path


# ═══════════════════════════════════════════════════════════════════════════
# Step 2: Reproject DEM ke EPSG:32748
# ═══════════════════════════════════════════════════════════════════════════
def reproject_dem(
    input_path: Path,
    output_path: Path,
    target_crs: str = TARGET_CRS,
    resolution_m: Optional[float] = None,
) -> Path:
    """
    Reproject DEM ke CRS target (EPSG:32748) via gdalwarp.
    Menggunakan bilinear resampling, kompresi LZW, dan tiling.
    """
    logger.info("Reproject DEM → %s", target_crs)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        "gdalwarp",
        "-overwrite",
        "-t_srs", target_crs,
        "-r", "bilinear",
        "-dstnodata", str(NODATA_VALUE),
        # Kompresi LZW tiled
        "-co", "COMPRESS=LZW",
        "-co", "TILED=YES",
        "-co", f"BLOCKXSIZE={GDAL_BLOCKSIZE}",
        "-co", f"BLOCKYSIZE={GDAL_BLOCKSIZE}",
        "-co", "BIGTIFF=IF_SAFER",
        # Batasi memori
        "-wm", str(MAX_MEMORY_MB),
        "-multi",
    ]

    if resolution_m:
        cmd.extend(["-tr", str(resolution_m), str(resolution_m)])

    cmd.extend([str(input_path), str(output_path)])

    logger.info("  CMD: %s", " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True)

    if result.returncode != 0:
        logger.error("gdalwarp reproject gagal:\n%s", result.stderr)
        raise RuntimeError(f"gdalwarp reproject gagal (rc={result.returncode})")

    _log_raster_info(output_path)
    return output_path


# ═══════════════════════════════════════════════════════════════════════════
# Step 3: Fill sinks (pit removal) – WhiteboxTools
# ═══════════════════════════════════════════════════════════════════════════
def fill_sinks(
    dem_path: Path,
    output_path: Path,
) -> Path:
    """
    Isi cekungan (sink/pit removal) menggunakan WhiteboxTools.
    Algoritma: breach_depressions_least_cost (lebih akurat dari simple fill).
    Fallback ke fill_depressions jika breach gagal.
    """
    import whitebox

    logger.info("Fill sinks (pit removal): %s", dem_path.name)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    wbt = whitebox.WhiteboxTools()
    wbt.set_verbose_mode(False)
    wbt.set_max_procs(1)  # Hemat memori

    # Konversi ke format yg didukung WhiteboxTools (non-compressed)
    # WhiteboxTools bisa baca GeoTIFF langsung, tapi kadang struggle
    # dengan kompresi LZW. Dekompresi dulu jika perlu.
    tmp_input = _ensure_uncompressed(dem_path)

    try:
        # Metode utama: breach depressions (lebih baik secara hidrologis)
        logger.info("  Mencoba breach_depressions_least_cost …")
        ret = wbt.breach_depressions_least_cost(
            dem=str(tmp_input),
            output=str(output_path),
            dist=10,            # max breach distance (piksel)
            fill=True,          # fill cekungan yg tidak bisa di-breach
        )

        if ret != 0 or not output_path.exists():
            raise RuntimeError("breach_depressions_least_cost gagal")

        logger.info("  Breach depressions berhasil.")

    except Exception as e:
        logger.warning("  Breach gagal (%s), fallback ke fill_depressions …", e)
        ret = wbt.fill_depressions(
            dem=str(tmp_input),
            output=str(output_path),
        )
        if ret != 0 or not output_path.exists():
            raise RuntimeError("fill_depressions juga gagal!")
        logger.info("  Fill depressions berhasil.")

    finally:
        # Bersihkan file temporari
        if tmp_input != dem_path and tmp_input.exists():
            tmp_input.unlink()
        gc.collect()

    _log_raster_info(output_path)
    return output_path


# ═══════════════════════════════════════════════════════════════════════════
# Step 4: D8 Flow Direction
# ═══════════════════════════════════════════════════════════════════════════
def compute_d8_flow_direction(
    filled_dem_path: Path,
    output_path: Path,
) -> Path:
    """
    Hitung D8 flow direction menggunakan WhiteboxTools.
    Output: raster integer 1–128 (arah aliran D8 standar).
    """
    import whitebox

    logger.info("Hitung D8 flow direction: %s", filled_dem_path.name)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    wbt = whitebox.WhiteboxTools()
    wbt.set_verbose_mode(False)
    wbt.set_max_procs(1)

    tmp_input = _ensure_uncompressed(filled_dem_path)

    try:
        ret = wbt.d8_pointer(
            dem=str(tmp_input),
            output=str(output_path),
        )
        if ret != 0 or not output_path.exists():
            raise RuntimeError("d8_pointer gagal!")
        logger.info("  D8 flow direction berhasil.")
    finally:
        if tmp_input != filled_dem_path and tmp_input.exists():
            tmp_input.unlink()
        gc.collect()

    _log_raster_info(output_path)
    return output_path


# ═══════════════════════════════════════════════════════════════════════════
# Step 5: D8 Flow Accumulation (Contributing Area)
# ═══════════════════════════════════════════════════════════════════════════
def compute_d8_flow_accumulation(
    d8_pointer_path: Path,
    filled_dem_path: Path,
    output_path: Path,
) -> Path:
    """
    Hitung D8 flow accumulation (jumlah piksel hulu / contributing area).
    """
    import whitebox

    logger.info("Hitung D8 flow accumulation …")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    wbt = whitebox.WhiteboxTools()
    wbt.set_verbose_mode(False)
    wbt.set_max_procs(1)

    tmp_pointer = _ensure_uncompressed(d8_pointer_path)
    tmp_dem = _ensure_uncompressed(filled_dem_path)

    try:
        ret = wbt.d8_flow_accumulation(
            i=str(tmp_dem),
            output=str(output_path),
            out_type="cells",           # jumlah sel upstream
            pntr=False,                 # input = DEM, bukan pointer
        )
        if ret != 0 or not output_path.exists():
            raise RuntimeError("d8_flow_accumulation gagal!")
        logger.info("  D8 flow accumulation berhasil.")
    finally:
        for tmp in [tmp_pointer, tmp_dem]:
            if tmp not in [d8_pointer_path, filled_dem_path] and tmp.exists():
                tmp.unlink()
        gc.collect()

    _log_raster_info(output_path)
    return output_path


# ═══════════════════════════════════════════════════════════════════════════
# Step 6: Delineasi jaringan sungai
# ═══════════════════════════════════════════════════════════════════════════
def extract_stream_network(
    flow_accum_path: Path,
    d8_pointer_path: Path,
    output_raster_path: Path,
    output_vector_path: Path,
    threshold: int = STREAM_THRESHOLD,
) -> tuple[Path, Path]:
    """
    Delineasi jaringan sungai berdasarkan threshold flow accumulation.
    Output:
      - Raster biner (1 = sungai, 0 = bukan)
      - Vector (Shapefile) jaringan sungai
    """
    import whitebox

    logger.info("Delineasi jaringan sungai (threshold=%d piksel) …", threshold)
    output_raster_path.parent.mkdir(parents=True, exist_ok=True)
    output_vector_path.parent.mkdir(parents=True, exist_ok=True)

    wbt = whitebox.WhiteboxTools()
    wbt.set_verbose_mode(False)
    wbt.set_max_procs(1)

    tmp_accum = _ensure_uncompressed(flow_accum_path)
    tmp_pointer = _ensure_uncompressed(d8_pointer_path)

    try:
        # 6a. Extract streams (raster biner)
        ret = wbt.extract_streams(
            flow_accum=str(tmp_accum),
            output=str(output_raster_path),
            threshold=float(threshold),
        )
        if ret != 0 or not output_raster_path.exists():
            raise RuntimeError("extract_streams gagal!")
        logger.info("  Stream raster berhasil: %s", output_raster_path.name)

        # 6b. Raster streams to vector
        ret = wbt.raster_streams_to_vector(
            streams=str(output_raster_path),
            d8_pntr=str(tmp_pointer),
            output=str(output_vector_path),
        )
        if ret != 0:
            logger.warning("  raster_streams_to_vector gagal, lanjutkan tanpa vector.")
        else:
            logger.info("  Stream vector berhasil: %s", output_vector_path.name)

    finally:
        for tmp in [tmp_accum, tmp_pointer]:
            if tmp not in [flow_accum_path, d8_pointer_path] and tmp.exists():
                tmp.unlink()
        gc.collect()

    return output_raster_path, output_vector_path


# ═══════════════════════════════════════════════════════════════════════════
# Step 7: Konversi ke format input RRI
# ═══════════════════════════════════════════════════════════════════════════
def convert_to_rri_format(
    dem_path: Path,
    flowdir_path: Path,
    flowacc_path: Path,
    stream_path: Path,
    output_dir: Path,
) -> dict[str, Path]:
    """
    Konversi raster ke format input model RRI:
      - dem.bin:     DEM (float32, binary)
      - dir.bin:     Flow direction (int32, binary)
      - acc.bin:     Flow accumulation (float32, binary)
      - rivnum.bin:  River network (int32, binary → 1=river, 0=slope)
      - header.txt:  Header file dengan metadata grid

    Format RRI: row-major binary flat file, little-endian.
    """
    from osgeo import gdal

    logger.info("Konversi ke format input RRI …")
    output_dir.mkdir(parents=True, exist_ok=True)

    result_paths: dict[str, Path] = {}

    # Referensi dari DEM untuk header
    ds = gdal.Open(str(dem_path))
    if ds is None:
        raise FileNotFoundError(f"Tidak bisa buka: {dem_path}")

    gt = ds.GetGeoTransform()
    ncols = ds.RasterXSize
    nrows = ds.RasterYSize
    cellsize_x = abs(gt[1])
    cellsize_y = abs(gt[5])
    xllcorner = gt[0]
    yllcorner = gt[3] - nrows * cellsize_y
    srs = ds.GetProjection()
    ds = None
    gc.collect()

    # Header file
    header_path = output_dir / "header.txt"
    header_content = (
        f"ncols         {ncols}\n"
        f"nrows         {nrows}\n"
        f"xllcorner     {xllcorner:.6f}\n"
        f"yllcorner     {yllcorner:.6f}\n"
        f"cellsize_x    {cellsize_x:.6f}\n"
        f"cellsize_y    {cellsize_y:.6f}\n"
        f"NODATA_value  {NODATA_VALUE}\n"
        f"crs           {TARGET_CRS}\n"
    )
    header_path.write_text(header_content)
    result_paths["header"] = header_path
    logger.info("  Header: %s (%d×%d, cellsize=%.2f m)", header_path.name, ncols, nrows, cellsize_x)

    # Konversi setiap raster → binary flat file
    conversions = {
        "dem.bin": (dem_path, np.float32),
        "dir.bin": (flowdir_path, np.int32),
        "acc.bin": (flowacc_path, np.float32),
        "rivnum.bin": (stream_path, np.int32),
    }

    for bin_name, (src_path, dtype) in conversions.items():
        out_bin = output_dir / bin_name
        _raster_to_binary(src_path, out_bin, dtype, ncols, nrows)
        result_paths[bin_name.split(".")[0]] = out_bin
        gc.collect()

    logger.info("  Konversi RRI selesai: %d file", len(result_paths))
    return result_paths


def _raster_to_binary(
    raster_path: Path,
    output_path: Path,
    dtype: type,
    expected_cols: int,
    expected_rows: int,
) -> None:
    """
    Baca raster band-1 secara block-wise dan tulis sebagai binary flat file.
    Hemat memori: baca per blok, bukan seluruh raster sekaligus.
    """
    from osgeo import gdal

    ds = gdal.Open(str(raster_path))
    if ds is None:
        raise FileNotFoundError(f"Tidak bisa buka: {raster_path}")

    band = ds.GetRasterBand(1)
    nodata_src = band.GetNoDataValue()

    block_x, block_y = band.GetBlockSize()
    ncols = ds.RasterXSize
    nrows = ds.RasterYSize

    with open(output_path, "wb") as f:
        for y_off in range(0, nrows, block_y):
            rows_to_read = min(block_y, nrows - y_off)
            for x_off in range(0, ncols, block_x):
                cols_to_read = min(block_x, ncols - x_off)

                block = band.ReadAsArray(x_off, y_off, cols_to_read, rows_to_read)
                block = block.astype(dtype)

                # Ganti nodata sumber dengan NODATA_VALUE kita
                if nodata_src is not None:
                    if np.isnan(nodata_src):
                        mask = np.isnan(block.astype(np.float64))
                    else:
                        mask = block == dtype(nodata_src)
                    block[mask] = dtype(NODATA_VALUE)

                f.write(block.tobytes())

    ds = None
    size_kb = output_path.stat().st_size / 1024
    logger.info("    %s → %.1f KB (%s)", output_path.name, size_kb, dtype.__name__)


# ═══════════════════════════════════════════════════════════════════════════
# Utility
# ═══════════════════════════════════════════════════════════════════════════
def _ensure_uncompressed(src_path: Path) -> Path:
    """
    WhiteboxTools sering gagal dengan LZW-compressed GeoTIFF.
    Buat salinan uncompressed jika perlu.
    """
    from osgeo import gdal

    ds = gdal.Open(str(src_path))
    if ds is None:
        return src_path

    md = ds.GetMetadata("IMAGE_STRUCTURE")
    compression = md.get("COMPRESSION", "NONE") if md else "NONE"
    ds = None

    if compression.upper() in ("NONE", ""):
        return src_path

    logger.info("    Dekompresi %s (kompresi=%s) …", src_path.name, compression)
    tmp_path = src_path.parent / f"_tmp_uncompressed_{src_path.stem}.tif"

    cmd = [
        "gdal_translate",
        "-co", "COMPRESS=NONE",
        "-co", "TILED=YES",
        str(src_path),
        str(tmp_path),
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    return tmp_path


def _log_raster_info(raster_path: Path) -> None:
    """Log dimensi dan ukuran file raster."""
    from osgeo import gdal

    ds = gdal.Open(str(raster_path))
    if ds:
        logger.info(
            "  Raster: %s (%d×%d, bands=%d, %.1f MB)",
            raster_path.name,
            ds.RasterXSize,
            ds.RasterYSize,
            ds.RasterCount,
            raster_path.stat().st_size / (1024 * 1024),
        )
        ds = None
    else:
        logger.warning("  Tidak bisa buka raster: %s", raster_path)


def save_preprocessing_summary(
    event_id: str,
    rri_files: dict[str, Path],
    output_dir: Path,
) -> Path:
    """Simpan ringkasan pre-processing sebagai JSON."""
    from datetime import datetime, timezone

    summary = {
        "event_id": event_id,
        "pipeline_step": "02_dem_preprocess",
        "target_crs": TARGET_CRS,
        "stream_threshold_pixels": STREAM_THRESHOLD,
        "rri_files": {k: str(v.name) for k, v in rri_files.items()},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    out_path = output_dir / f"preprocess_summary_{event_id}.json"
    with open(out_path, "w") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)

    logger.info("Summary disimpan: %s", out_path)
    return out_path


# ═══════════════════════════════════════════════════════════════════════════
# Main
# ═══════════════════════════════════════════════════════════════════════════
def main(event_id: str) -> None:
    """Alur utama: clip → reproject → fill → flowdir → flowacc → streams → RRI."""
    logger.info("=" * 70)
    logger.info("Pipeline 02 – DEM Pre-processing untuk RRI")
    logger.info("Event ID: %s", event_id)
    logger.info("=" * 70)

    # Validasi input
    if not DEM_SRC.exists():
        raise FileNotFoundError(f"DEM sumber tidak ditemukan: {DEM_SRC}")
    if not DAS_SHP.exists():
        raise FileNotFoundError(f"Shapefile DAS tidak ditemukan: {DAS_SHP}")

    config = load_config()
    event_meta = load_event_meta(event_id)
    logger.info("Event: %s", event_meta.get("event_name", "?"))

    # Direktori output per event
    work_dir = OUTPUT_DIR / "dem_preprocess" / event_id
    work_dir.mkdir(parents=True, exist_ok=True)

    # Direktori RRI
    rri_dir = OUTPUT_DIR / "rri_input" / event_id
    rri_dir.mkdir(parents=True, exist_ok=True)

    # --- Step 1: Clip DEM ke DAS ---
    logger.info("─" * 50)
    logger.info("STEP 1/7: Clip DEM ke batas DAS Citarum")
    dem_clipped = clip_dem_to_das(
        dem_src=DEM_SRC,
        shp_path=DAS_SHP,
        output_path=work_dir / "dem_clipped_4326.tif",
    )
    gc.collect()

    # --- Step 2: Reproject ke UTM 48S ---
    logger.info("─" * 50)
    logger.info("STEP 2/7: Reproject DEM → %s", TARGET_CRS)
    dem_utm = reproject_dem(
        input_path=dem_clipped,
        output_path=work_dir / "dem_utm48s.tif",
        target_crs=TARGET_CRS,
    )
    gc.collect()

    # --- Step 3: Fill sinks ---
    logger.info("─" * 50)
    logger.info("STEP 3/7: Fill sinks (pit removal)")
    dem_filled = fill_sinks(
        dem_path=dem_utm,
        output_path=work_dir / "dem_filled.tif",
    )
    gc.collect()

    # --- Step 4: D8 Flow Direction ---
    logger.info("─" * 50)
    logger.info("STEP 4/7: D8 Flow Direction")
    flowdir = compute_d8_flow_direction(
        filled_dem_path=dem_filled,
        output_path=work_dir / "d8_flowdir.tif",
    )
    gc.collect()

    # --- Step 5: D8 Flow Accumulation ---
    logger.info("─" * 50)
    logger.info("STEP 5/7: D8 Flow Accumulation")
    flowacc = compute_d8_flow_accumulation(
        d8_pointer_path=flowdir,
        filled_dem_path=dem_filled,
        output_path=work_dir / "d8_flowacc.tif",
    )
    gc.collect()

    # --- Step 6: Extract Stream Network ---
    logger.info("─" * 50)
    logger.info("STEP 6/7: Delineasi jaringan sungai")
    stream_raster, stream_vector = extract_stream_network(
        flow_accum_path=flowacc,
        d8_pointer_path=flowdir,
        output_raster_path=work_dir / "streams.tif",
        output_vector_path=work_dir / "streams.shp",
        threshold=STREAM_THRESHOLD,
    )
    gc.collect()

    # --- Step 7: Convert to RRI format ---
    logger.info("─" * 50)
    logger.info("STEP 7/7: Konversi ke format input RRI")
    rri_files = convert_to_rri_format(
        dem_path=dem_filled,
        flowdir_path=flowdir,
        flowacc_path=flowacc,
        stream_path=stream_raster,
        output_dir=rri_dir,
    )
    gc.collect()

    # --- Summary ---
    save_preprocessing_summary(event_id, rri_files, rri_dir)

    # Bersihkan memori akhir
    gc.collect()
    logger.info("=" * 70)
    logger.info("Pipeline 02 selesai. ✓")
    logger.info("  Intermediate: %s", work_dir)
    logger.info("  RRI input:    %s", rri_dir)
    logger.info("=" * 70)


# ═══════════════════════════════════════════════════════════════════════════
# CLI entry point
# ═══════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Pipeline 02 – DEM Pre-processing untuk model hidrologi RRI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Contoh:
  python 02_dem_preprocess.py --event-id SIKLON-SENYAR-2025-11
  python 02_dem_preprocess.py --event-id SIKLON-SENYAR-2025-11 --stream-threshold 1000
        """,
    )
    parser.add_argument(
        "--event-id",
        required=True,
        help="ID kejadian banjir (untuk penamaan output directory)",
    )
    parser.add_argument(
        "--stream-threshold",
        type=int,
        default=STREAM_THRESHOLD,
        help=f"Threshold flow accumulation untuk delineasi sungai (default: {STREAM_THRESHOLD})",
    )
    parser.add_argument(
        "--resolution",
        type=float,
        default=None,
        help="Target resolusi DEM (meter). Default: gunakan resolusi asli (~30 m).",
    )

    args = parser.parse_args()

    # Override global threshold jika diberikan
    if args.stream_threshold != STREAM_THRESHOLD:
        STREAM_THRESHOLD = args.stream_threshold

    try:
        main(args.event_id)
    except KeyboardInterrupt:
        logger.info("Dibatalkan oleh pengguna.")
        sys.exit(130)
    except Exception as exc:
        logger.exception("Pipeline 02 gagal: %s", exc)
        sys.exit(1)
    finally:
        gc.collect()
