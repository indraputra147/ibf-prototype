#!/usr/bin/env python3
"""
Pipeline Step 03 – RRI Model Runner
=====================================
Konversi grid hujan (GeoTIFF) ke format ASCII input RRI secara chunked,
buat/perbarui file konfigurasi/namelist RRI, dan jalankan binary RRI.

Workflow:
  1. Konversi rainfall GeoTIFF → RRI ASCII rain grid (chunked rasterio)
  2. Generate/update RRI namelist (config) file
  3. Jalankan binary RRI via subprocess di working dir terisolasi
  4. Parse output & simpan log

CLI: python 03_rri_runner.py --event-id SIKLON-SENYAR-2025-11

Dependensi: rasterio, numpy, pyyaml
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
import textwrap
from datetime import datetime, timedelta, timezone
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
OUTPUT_DIR = PROJECT_ROOT / "output"

# Default RRI binary location (can override via env or arg)
RRI_BINARY_DEFAULT = (
    PROJECT_ROOT / "RRI-CUI" / "source" / "rri_1_4_2_7_ifx"
)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s – %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("03_rri_runner")

# ---------------------------------------------------------------------------
# Constants – RRI model parameters
# ---------------------------------------------------------------------------
RRI_TIMESTEP_S = 60             # detik
MANNING_N_CHANNEL = 0.03        # koefisien Manning saluran
MANNING_N_FLOODPLAIN = 0.10     # koefisien Manning dataran banjir
NODATA_VALUE = -9999.0
CHUNK_SIZE = 512                # block size untuk rasterio chunked read
RRI_TIMEOUT_S = 3600            # max 1 jam untuk RRI run
MAX_OMP_THREADS = 2             # batasi thread supaya hemat RAM


# ═══════════════════════════════════════════════════════════════════════════
# Helper: load config
# ═══════════════════════════════════════════════════════════════════════════
def load_config() -> dict:
    with open(CONFIG_PATH, "r") as f:
        return yaml.safe_load(f)


def load_event_meta(event_id: str) -> dict:
    meta_path = DATA_DIR / "sample_event" / "event_meta.json"
    with open(meta_path, "r") as f:
        return json.load(f)


# ═══════════════════════════════════════════════════════════════════════════
# Step 1: Konversi rainfall GeoTIFF → RRI ASCII (chunked)
# ═══════════════════════════════════════════════════════════════════════════
def geotiff_to_rri_ascii(
    tif_path: Path,
    output_path: Path,
    nodata: float = NODATA_VALUE,
    chunk_size: int = CHUNK_SIZE,
) -> Path:
    """
    Konversi satu file GeoTIFF curah hujan ke format ASCII grid RRI.

    Format RRI rainfall ASCII:
        ncols        <int>
        nrows        <int>
        xllcorner    <float>
        yllcorner    <float>
        cellsize     <float>
        NODATA_value <float>
        <data rows ...>

    Pembacaan rasterio secara chunked (window) untuk hemat memori.
    """
    import rasterio
    from rasterio.windows import Window

    output_path.parent.mkdir(parents=True, exist_ok=True)

    with rasterio.open(tif_path) as src:
        transform = src.transform
        ncols = src.width
        nrows = src.height
        src_nodata = src.nodata

        # Hitung parameter grid
        cellsize_x = abs(transform.a)
        cellsize_y = abs(transform.e)
        cellsize = min(cellsize_x, cellsize_y)
        xllcorner = transform.c
        yllcorner = transform.f - nrows * cellsize_y

        # Tulis header
        with open(output_path, "w") as f:
            f.write(f"ncols        {ncols}\n")
            f.write(f"nrows        {nrows}\n")
            f.write(f"xllcorner    {xllcorner:.10f}\n")
            f.write(f"yllcorner    {yllcorner:.10f}\n")
            f.write(f"cellsize     {cellsize:.10f}\n")
            f.write(f"NODATA_value {nodata}\n")

            # Tulis data per chunk baris
            for row_off in range(0, nrows, chunk_size):
                win_height = min(chunk_size, nrows - row_off)
                window = Window(0, row_off, ncols, win_height)
                data = src.read(1, window=window).astype(np.float32)

                # Replace nodata
                if src_nodata is not None:
                    if np.isnan(src_nodata):
                        data[np.isnan(data)] = nodata
                    else:
                        data[data == src_nodata] = nodata

                # Replace remaining NaN
                data[np.isnan(data)] = nodata

                # Tulis baris demi baris
                for row in data:
                    line = " ".join(f"{v:.4f}" for v in row)
                    f.write(line + "\n")

                del data
                gc.collect()

    logger.info("  Konversi OK: %s → %s (%d×%d)", tif_path.name, output_path.name, ncols, nrows)
    return output_path


def convert_all_rainfall(
    rainfall_dir: Path,
    output_dir: Path,
    pattern: str = "gsmap_*.tif",
) -> list[Path]:
    """
    Konversi semua file GeoTIFF curah hujan di directory ke ASCII grid RRI.
    Returns list of ASCII file paths, sorted chronologically.
    """
    tif_files = sorted(rainfall_dir.glob(pattern))
    if not tif_files:
        logger.warning("Tidak ada file rainfall ditemukan di %s (pattern=%s)", rainfall_dir, pattern)
        return []

    logger.info("Konversi %d file rainfall → ASCII RRI …", len(tif_files))
    output_dir.mkdir(parents=True, exist_ok=True)

    ascii_files: list[Path] = []
    for i, tif in enumerate(tif_files):
        out_path = output_dir / (tif.stem + ".asc")
        geotiff_to_rri_ascii(tif, out_path)
        ascii_files.append(out_path)

        if (i + 1) % 10 == 0:
            gc.collect()
            logger.info("  Progress: %d/%d", i + 1, len(tif_files))

    return ascii_files


# ═══════════════════════════════════════════════════════════════════════════
# Step 2: Generate file daftar rain dan konfigurasi/namelist RRI
# ═══════════════════════════════════════════════════════════════════════════
def generate_rain_list(
    ascii_files: list[Path],
    output_path: Path,
    timestep_s: int = RRI_TIMESTEP_S,
) -> Path:
    """
    Buat file daftar rainfall untuk RRI (rain_list.txt).
    Format:
        <jumlah_timestep>
        <timestep_detik>
        <path_rain_1>
        <path_rain_2>
        ...
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with open(output_path, "w") as f:
        f.write(f"{len(ascii_files)}\n")
        f.write(f"{timestep_s}\n")
        for asc in ascii_files:
            f.write(f"{asc.name}\n")

    logger.info("Rain list: %s (%d files, dt=%ds)", output_path.name, len(ascii_files), timestep_s)
    return output_path


def generate_rri_namelist(
    work_dir: Path,
    rri_input_dir: Path,
    rain_dir: Path,
    output_dir: Path,
    n_timesteps: int,
    timestep_s: int = RRI_TIMESTEP_S,
    manning_channel: float = MANNING_N_CHANNEL,
    manning_floodplain: float = MANNING_N_FLOODPLAIN,
) -> Path:
    """
    Buat file namelist/konfigurasi RRI (rri_config.txt / RRI_Input.txt).

    Ini adalah file kontrol utama yang dibaca oleh binary RRI.
    Format sesuai RRI v1.4.2 manual (Fortran namelist style).
    """
    namelist_path = work_dir / "RRI_Input.txt"

    # Pastikan header.txt ada di rri_input_dir
    header_path = rri_input_dir / "header.txt"
    if header_path.exists():
        header_info = header_path.read_text()
        # Parse ncols/nrows dari header
        header_lines = header_info.strip().split("\n")
        header_dict = {}
        for line in header_lines:
            parts = line.split()
            if len(parts) >= 2:
                header_dict[parts[0].lower()] = parts[1]
        ncols = int(header_dict.get("ncols", 100))
        nrows = int(header_dict.get("nrows", 100))
        cellsize = float(header_dict.get("cellsize_x", header_dict.get("cellsize", 30.0)))
    else:
        ncols, nrows, cellsize = 100, 100, 30.0
        logger.warning("header.txt tidak ditemukan, gunakan default %d×%d", ncols, nrows)

    content = textwrap.dedent(f"""\
    ! ============================================================
    ! RRI Model Configuration – Generated by IBF Pipeline
    ! ============================================================
    ! Generated: {datetime.now(timezone.utc).isoformat()}
    !
    ! --- Grid Information ---
    ncols             {ncols}
    nrows             {nrows}
    cellsize          {cellsize:.6f}
    !
    ! --- Time Parameters ---
    dt                {timestep_s}
    num_of_timestep   {n_timesteps}
    output_interval   {max(1, n_timesteps // 24)}
    !
    ! --- Input Files ---
    dem_file          {rri_input_dir / 'dem.bin'}
    dir_file          {rri_input_dir / 'dir.bin'}
    acc_file          {rri_input_dir / 'acc.bin'}
    rivnum_file       {rri_input_dir / 'rivnum.bin'}
    rain_list_file    {rain_dir / 'rain_list.txt'}
    rain_dir          {rain_dir}
    !
    ! --- Output ---
    output_dir        {output_dir}
    !
    ! --- Manning's Roughness ---
    mann_channel      {manning_channel:.4f}
    mann_floodplain   {manning_floodplain:.4f}
    !
    ! --- River Parameters ---
    riv_thresh        500
    riv_width_coef    7.0
    riv_width_exp     0.5
    riv_depth_coef    0.3
    riv_depth_exp     0.4
    !
    ! --- Slope Parameters ---
    slope_ka          0.001
    slope_da          1.0
    slope_dm          0.01
    !
    ! --- Numerical Scheme ---
    scheme            1
    courant_number    0.5
    !
    ! --- Boundary Condition ---
    downstream_bc     1
    """)

    namelist_path.write_text(content)
    logger.info("Namelist RRI: %s", namelist_path)
    return namelist_path


# ═══════════════════════════════════════════════════════════════════════════
# Step 3: Jalankan binary RRI
# ═══════════════════════════════════════════════════════════════════════════
def run_rri_binary(
    rri_binary: Path,
    work_dir: Path,
    namelist_path: Path,
    log_path: Path,
    timeout_s: int = RRI_TIMEOUT_S,
    max_threads: int = MAX_OMP_THREADS,
) -> int:
    """
    Jalankan binary RRI di working directory terisolasi.

    Features:
      - cwd terisolasi (work_dir)
      - Pembatasan thread via OMP_NUM_THREADS
      - Timeout via subprocess
      - Logging stdout/stderr ke file
      - Return code handling

    Returns:
        Return code dari proses RRI (0 = sukses).
    """
    if not rri_binary.exists():
        raise FileNotFoundError(
            f"Binary RRI tidak ditemukan: {rri_binary}\n"
            f"Pastikan RRI sudah dikompilasi. Lihat RRI-CUI/source/."
        )

    # Pastikan binary executable
    if not os.access(str(rri_binary), os.X_OK):
        logger.info("Menambahkan permission executable ke %s", rri_binary)
        os.chmod(str(rri_binary), 0o755)

    # Environment: batasi thread
    env = os.environ.copy()
    env["OMP_NUM_THREADS"] = str(max_threads)
    env["OMP_STACKSIZE"] = "64M"
    env["MALLOC_TRIM_THRESHOLD_"] = "131072"  # agresif free memori

    logger.info("=" * 60)
    logger.info("Menjalankan RRI binary …")
    logger.info("  Binary    : %s", rri_binary)
    logger.info("  Workdir   : %s", work_dir)
    logger.info("  Namelist  : %s", namelist_path.name)
    logger.info("  Timeout   : %d s", timeout_s)
    logger.info("  Threads   : %d", max_threads)
    logger.info("=" * 60)

    log_path.parent.mkdir(parents=True, exist_ok=True)

    with open(log_path, "w") as logfile:
        logfile.write(f"=== RRI Run Log ===\n")
        logfile.write(f"Start: {datetime.now().isoformat()}\n")
        logfile.write(f"Binary: {rri_binary}\n")
        logfile.write(f"Config: {namelist_path}\n\n")
        logfile.flush()

        try:
            proc = subprocess.run(
                [str(rri_binary), str(namelist_path.name)],
                cwd=str(work_dir),
                env=env,
                stdout=logfile,
                stderr=subprocess.STDOUT,
                timeout=timeout_s,
            )
            rc = proc.returncode

        except subprocess.TimeoutExpired:
            logger.error("RRI TIMEOUT setelah %d detik!", timeout_s)
            logfile.write(f"\n\n!!! TIMEOUT after {timeout_s}s !!!\n")
            rc = -1

        except Exception as e:
            logger.error("RRI error: %s", e)
            logfile.write(f"\n\n!!! ERROR: {e} !!!\n")
            rc = -2

        logfile.write(f"\nEnd: {datetime.now().isoformat()}\n")
        logfile.write(f"Return code: {rc}\n")

    if rc == 0:
        logger.info("RRI selesai sukses (rc=0). Log: %s", log_path)
    else:
        logger.error("RRI gagal (rc=%d). Log: %s", rc, log_path)

    return rc


# ═══════════════════════════════════════════════════════════════════════════
# Step 4: Parse RRI output → GeoTIFF kedalaman banjir
# ═══════════════════════════════════════════════════════════════════════════
def parse_rri_output(
    rri_output_dir: Path,
    rri_input_dir: Path,
    geotiff_output_dir: Path,
) -> list[Path]:
    """
    Parse binary output RRI (depth_*.bin) → GeoTIFF.
    Baca header dari rri_input_dir/header.txt.
    """
    import rasterio
    from rasterio.crs import CRS
    from rasterio.transform import from_origin

    geotiff_output_dir.mkdir(parents=True, exist_ok=True)

    # Baca header
    header_path = rri_input_dir / "header.txt"
    header_dict = {}
    if header_path.exists():
        for line in header_path.read_text().strip().split("\n"):
            parts = line.split()
            if len(parts) >= 2:
                header_dict[parts[0].lower()] = parts[1]

    ncols = int(header_dict.get("ncols", 100))
    nrows = int(header_dict.get("nrows", 100))
    cellsize_x = float(header_dict.get("cellsize_x", header_dict.get("cellsize", 30.0)))
    cellsize_y = float(header_dict.get("cellsize_y", cellsize_x))
    xllcorner = float(header_dict.get("xllcorner", 0.0))
    yllcorner = float(header_dict.get("yllcorner", 0.0))
    crs_str = header_dict.get("crs", "EPSG:32748")

    # Transform: from upper-left corner
    xul = xllcorner
    yul = yllcorner + nrows * cellsize_y
    transform = from_origin(xul, yul, cellsize_x, cellsize_y)

    # Cari semua file depth output
    depth_files = sorted(rri_output_dir.glob("depth_*.bin"))
    if not depth_files:
        # Coba pattern lain
        depth_files = sorted(rri_output_dir.glob("*.out"))

    if not depth_files:
        logger.warning("Tidak ada file output RRI ditemukan di %s", rri_output_dir)
        return []

    logger.info("Parse %d file output RRI → GeoTIFF …", len(depth_files))
    geotiff_files: list[Path] = []

    for binf in depth_files:
        expected_size = ncols * nrows * 4  # float32
        actual_size = binf.stat().st_size

        if actual_size < expected_size:
            logger.warning("  Skip %s: ukuran (%d) < expected (%d)", binf.name, actual_size, expected_size)
            continue

        data = np.fromfile(str(binf), dtype=np.float32).reshape(nrows, ncols)

        out_tif = geotiff_output_dir / (binf.stem + ".tif")
        with rasterio.open(
            out_tif,
            "w",
            driver="GTiff",
            width=ncols,
            height=nrows,
            count=1,
            dtype="float32",
            crs=CRS.from_string(crs_str),
            transform=transform,
            nodata=NODATA_VALUE,
            compress="lzw",
            tiled=True,
            blockxsize=256,
            blockysize=256,
        ) as dst:
            dst.write(data, 1)

        geotiff_files.append(out_tif)
        del data
        gc.collect()

    logger.info("  Dihasilkan %d GeoTIFF dari output RRI.", len(geotiff_files))
    return geotiff_files


# ═══════════════════════════════════════════════════════════════════════════
# Convenience: generate max-depth composite
# ═══════════════════════════════════════════════════════════════════════════
def compute_max_depth(
    depth_tifs: list[Path],
    output_path: Path,
) -> Path:
    """
    Hitung kedalaman genangan maksimum dari seluruh timestep RRI.
    Chunked read untuk hemat memori.
    """
    import rasterio
    from rasterio.windows import Window

    if not depth_tifs:
        raise ValueError("Tidak ada file depth GeoTIFF untuk diproses!")

    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Ambil metadata dari file pertama
    with rasterio.open(depth_tifs[0]) as ref:
        profile = ref.profile.copy()
        ncols = ref.width
        nrows = ref.height

    profile.update(compress="lzw", tiled=True, blockxsize=256, blockysize=256)

    logger.info("Hitung max depth dari %d timestep (%d×%d) …", len(depth_tifs), ncols, nrows)

    with rasterio.open(output_path, "w", **profile) as dst:
        for row_off in range(0, nrows, CHUNK_SIZE):
            win_h = min(CHUNK_SIZE, nrows - row_off)
            window = Window(0, row_off, ncols, win_h)

            max_chunk = np.full((win_h, ncols), -np.inf, dtype=np.float32)

            for tif_path in depth_tifs:
                with rasterio.open(tif_path) as src:
                    chunk = src.read(1, window=window)
                    valid = chunk != NODATA_VALUE
                    max_chunk = np.where(valid, np.maximum(max_chunk, chunk), max_chunk)

            # Replace -inf → nodata
            max_chunk[max_chunk == -np.inf] = NODATA_VALUE
            dst.write(max_chunk, 1, window=window)

            del max_chunk
            gc.collect()

    logger.info("Max depth raster: %s", output_path)
    return output_path


# ═══════════════════════════════════════════════════════════════════════════
# Summary
# ═══════════════════════════════════════════════════════════════════════════
def save_run_summary(
    event_id: str,
    return_code: int,
    n_rain_files: int,
    n_depth_files: int,
    output_dir: Path,
) -> Path:
    summary = {
        "event_id": event_id,
        "pipeline_step": "03_rri_runner",
        "rri_return_code": return_code,
        "n_rain_ascii": n_rain_files,
        "n_depth_output": n_depth_files,
        "timestep_s": RRI_TIMESTEP_S,
        "manning_channel": MANNING_N_CHANNEL,
        "manning_floodplain": MANNING_N_FLOODPLAIN,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    out_path = output_dir / f"rri_run_summary_{event_id}.json"
    with open(out_path, "w") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)
    logger.info("Summary: %s", out_path)
    return out_path


# ═══════════════════════════════════════════════════════════════════════════
# Main
# ═══════════════════════════════════════════════════════════════════════════
def main(event_id: str, rri_binary: Optional[Path] = None) -> None:
    logger.info("=" * 70)
    logger.info("Pipeline 03 – RRI Model Runner")
    logger.info("Event ID: %s", event_id)
    logger.info("=" * 70)

    config = load_config()
    event_meta = load_event_meta(event_id)

    # Resolve binary
    if rri_binary is None:
        rri_binary = Path(os.environ.get("RRI_BINARY", str(RRI_BINARY_DEFAULT)))

    # Directories
    rainfall_dir = OUTPUT_DIR / "rainfall" / event_id
    rri_input_dir = OUTPUT_DIR / "rri_input" / event_id
    work_dir = OUTPUT_DIR / "rri_run" / event_id
    rain_ascii_dir = work_dir / "rain_ascii"
    rri_output_dir = work_dir / "output"
    depth_tif_dir = OUTPUT_DIR / "flood_depth" / event_id

    for d in [work_dir, rain_ascii_dir, rri_output_dir, depth_tif_dir]:
        d.mkdir(parents=True, exist_ok=True)

    # --- Step 1: Konversi rainfall → ASCII ---
    logger.info("─" * 50)
    logger.info("STEP 1/4: Konversi rainfall GeoTIFF → ASCII RRI")
    ascii_files = convert_all_rainfall(rainfall_dir, rain_ascii_dir)

    if not ascii_files:
        logger.warning("Tidak ada file rainfall. Periksa output pipeline 01.")
        logger.info("Lanjutkan tanpa rainfall (dry run) …")
        # Buat dummy file untuk testing
        dummy = rain_ascii_dir / "dummy_rain.asc"
        dummy.write_text("ncols        10\nnrows        10\nxllcorner    0\nyllcorner    0\ncellsize     30\nNODATA_value -9999\n" + "\n".join(["0 " * 10] * 10))
        ascii_files = [dummy]

    gc.collect()

    # --- Step 2: Generate namelist ---
    logger.info("─" * 50)
    logger.info("STEP 2/4: Generate RRI namelist")

    # Buat rain list
    rain_list = generate_rain_list(ascii_files, rain_ascii_dir / "rain_list.txt")

    # Hitung jumlah timestep
    lead_hours = event_meta.get("lead_time_hours", 24)
    n_timesteps = (lead_hours * 3600) // RRI_TIMESTEP_S

    namelist = generate_rri_namelist(
        work_dir=work_dir,
        rri_input_dir=rri_input_dir,
        rain_dir=rain_ascii_dir,
        output_dir=rri_output_dir,
        n_timesteps=n_timesteps,
    )

    # Copy binary input files ke work_dir (symlink jika bisa)
    for needed in ["dem.bin", "dir.bin", "acc.bin", "rivnum.bin", "header.txt"]:
        src = rri_input_dir / needed
        dst = work_dir / needed
        if src.exists() and not dst.exists():
            try:
                dst.symlink_to(src)
            except OSError:
                shutil.copy2(src, dst)

    gc.collect()

    # --- Step 3: Jalankan RRI ---
    logger.info("─" * 50)
    logger.info("STEP 3/4: Jalankan binary RRI")

    log_path = work_dir / "rri_run.log"
    rc = -99

    if rri_binary.exists():
        rc = run_rri_binary(
            rri_binary=rri_binary,
            work_dir=work_dir,
            namelist_path=namelist,
            log_path=log_path,
        )
    else:
        logger.warning(
            "Binary RRI tidak ditemukan di %s. Skip eksekusi.\n"
            "  Set RRI_BINARY env var atau compile RRI terlebih dahulu.",
            rri_binary,
        )
        rc = -99

    gc.collect()

    # --- Step 4: Parse output ---
    logger.info("─" * 50)
    logger.info("STEP 4/4: Parse output RRI → GeoTIFF")

    depth_tifs: list[Path] = []
    if rc == 0:
        depth_tifs = parse_rri_output(rri_output_dir, rri_input_dir, depth_tif_dir)
        if depth_tifs:
            max_depth_path = depth_tif_dir / f"max_depth_{event_id}.tif"
            compute_max_depth(depth_tifs, max_depth_path)
    else:
        logger.warning("Skip parse output: RRI rc=%d (bukan 0).", rc)

    # --- Summary ---
    save_run_summary(event_id, rc, len(ascii_files), len(depth_tifs), work_dir)

    gc.collect()
    logger.info("=" * 70)
    logger.info("Pipeline 03 selesai (rc=%d). ✓" if rc == 0 else "Pipeline 03 selesai (rc=%d). ⚠", rc)
    logger.info("=" * 70)


# ═══════════════════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Pipeline 03 – Jalankan model RRI (Rainfall-Runoff-Inundation)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
        Contoh:
          python 03_rri_runner.py --event-id SIKLON-SENYAR-2025-11
          RRI_BINARY=/opt/rri/rri_1_4_2_7_ifx python 03_rri_runner.py --event-id SIKLON-SENYAR-2025-11
        """),
    )
    parser.add_argument("--event-id", required=True, help="ID kejadian banjir")
    parser.add_argument("--rri-binary", type=Path, default=None, help="Path ke binary RRI (override)")
    parser.add_argument("--timeout", type=int, default=RRI_TIMEOUT_S, help=f"Timeout RRI (detik, default {RRI_TIMEOUT_S})")

    args = parser.parse_args()

    if args.timeout != RRI_TIMEOUT_S:
        RRI_TIMEOUT_S = args.timeout

    try:
        main(args.event_id, rri_binary=args.rri_binary)
    except KeyboardInterrupt:
        logger.info("Dibatalkan oleh pengguna.")
        sys.exit(130)
    except Exception as exc:
        logger.exception("Pipeline 03 gagal: %s", exc)
        sys.exit(1)
    finally:
        gc.collect()
