#!/usr/bin/env python3
"""
Pipeline Step 04 – SAR-Based Flood Validation
===============================================
Validasi hasil genangan model RRI terhadap data referensi genangan
dari Sentinel-1 GRD (SAR) atau peta genangan lain.

Metrik validasi:
  • POD  – Probability of Detection (Hit Rate)
  • FAR  – False Alarm Ratio
  • CSI  – Critical Success Index (Threat Score)
  • F1   – F1 Score (harmonic mean precision & recall)
  • Bias – Frequency Bias

Pembacaan blok/mask agar hemat memori (target ≤ 4 GB RAM).

CLI: python 04_sar_validate.py --event-id SIKLON-SENYAR-2025-11

Dependensi: rasterio, numpy, pyyaml
"""

from __future__ import annotations

import argparse
import gc
import json
import logging
import sys
import textwrap
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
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

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s – %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("04_sar_validate")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
DEPTH_THRESHOLD_M = 0.05       # min depth dianggap genangan (model)
BACKSCATTER_THRESHOLD_DB = -15  # threshold Sentinel-1 VV untuk genangan
CHUNK_SIZE = 512               # block size untuk chunked read
NODATA_VALUE = -9999.0


# ═══════════════════════════════════════════════════════════════════════════
# Data class: Confusion Matrix & Metrics
# ═══════════════════════════════════════════════════════════════════════════
@dataclass
class FloodValidationMetrics:
    """Contingency table dan metrik validasi genangan."""
    hits: int = 0           # True Positive: model=flood, ref=flood
    misses: int = 0         # False Negative: model=dry, ref=flood
    false_alarms: int = 0   # False Positive: model=flood, ref=dry
    correct_negatives: int = 0  # True Negative: both dry
    total_valid_pixels: int = 0

    @property
    def pod(self) -> float:
        """Probability of Detection (Hit Rate / Recall)."""
        denom = self.hits + self.misses
        return self.hits / denom if denom > 0 else 0.0

    @property
    def far(self) -> float:
        """False Alarm Ratio."""
        denom = self.hits + self.false_alarms
        return self.false_alarms / denom if denom > 0 else 0.0

    @property
    def csi(self) -> float:
        """Critical Success Index (Threat Score)."""
        denom = self.hits + self.misses + self.false_alarms
        return self.hits / denom if denom > 0 else 0.0

    @property
    def precision(self) -> float:
        """Precision (Positive Predictive Value)."""
        denom = self.hits + self.false_alarms
        return self.hits / denom if denom > 0 else 0.0

    @property
    def f1(self) -> float:
        """F1 Score."""
        p = self.precision
        r = self.pod
        return 2 * p * r / (p + r) if (p + r) > 0 else 0.0

    @property
    def bias(self) -> float:
        """Frequency Bias."""
        denom = self.hits + self.misses
        return (self.hits + self.false_alarms) / denom if denom > 0 else 0.0

    def summary_dict(self) -> dict:
        return {
            "contingency": {
                "hits": self.hits,
                "misses": self.misses,
                "false_alarms": self.false_alarms,
                "correct_negatives": self.correct_negatives,
            },
            "metrics": {
                "POD": round(self.pod, 4),
                "FAR": round(self.far, 4),
                "CSI": round(self.csi, 4),
                "F1": round(self.f1, 4),
                "Bias": round(self.bias, 4),
                "Precision": round(self.precision, 4),
            },
            "total_valid_pixels": self.total_valid_pixels,
        }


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
# Core: SAR preprocessing (Sentinel-1 GRD → flood mask)
# ═══════════════════════════════════════════════════════════════════════════
def sar_to_flood_mask(
    sar_path: Path,
    output_path: Path,
    threshold_db: float = BACKSCATTER_THRESHOLD_DB,
    band: int = 1,
) -> Path:
    """
    Konversi Sentinel-1 GRD (VV backscatter dalam dB) ke peta biner genangan.
    Piksel dengan backscatter < threshold → genangan (1), lainnya → 0.

    Pembacaan chunked (window) untuk hemat memori.
    """
    import rasterio
    from rasterio.windows import Window

    logger.info("SAR → flood mask: %s (threshold=%.1f dB)", sar_path.name, threshold_db)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with rasterio.open(sar_path) as src:
        profile = src.profile.copy()
        profile.update(
            dtype="uint8",
            count=1,
            compress="lzw",
            nodata=255,
        )
        ncols, nrows = src.width, src.height
        src_nodata = src.nodata

        with rasterio.open(output_path, "w", **profile) as dst:
            for row_off in range(0, nrows, CHUNK_SIZE):
                win_h = min(CHUNK_SIZE, nrows - row_off)
                window = Window(0, row_off, ncols, win_h)

                data = src.read(band, window=window).astype(np.float32)

                # Mask nodata
                if src_nodata is not None:
                    valid = ~np.isclose(data, src_nodata)
                else:
                    valid = ~np.isnan(data)

                # Threshold: backscatter < threshold → flood
                flood = np.zeros(data.shape, dtype=np.uint8)
                flood[valid & (data < threshold_db)] = 1
                flood[~valid] = 255  # nodata

                dst.write(flood, 1, window=window)

                del data, flood
                gc.collect()

    logger.info("  Flood mask: %s", output_path.name)
    return output_path


def model_to_flood_mask(
    depth_path: Path,
    output_path: Path,
    threshold_m: float = DEPTH_THRESHOLD_M,
) -> Path:
    """
    Konversi raster kedalaman genangan model → peta biner genangan.
    Piksel depth ≥ threshold → genangan (1), lainnya → 0.
    """
    import rasterio
    from rasterio.windows import Window

    logger.info("Model depth → flood mask: %s (threshold=%.3f m)", depth_path.name, threshold_m)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with rasterio.open(depth_path) as src:
        profile = src.profile.copy()
        profile.update(dtype="uint8", count=1, compress="lzw", nodata=255)
        ncols, nrows = src.width, src.height
        src_nodata = src.nodata

        with rasterio.open(output_path, "w", **profile) as dst:
            for row_off in range(0, nrows, CHUNK_SIZE):
                win_h = min(CHUNK_SIZE, nrows - row_off)
                window = Window(0, row_off, ncols, win_h)

                data = src.read(1, window=window).astype(np.float32)

                if src_nodata is not None:
                    valid = ~np.isclose(data, src_nodata) & ~np.isnan(data)
                else:
                    valid = ~np.isnan(data)

                flood = np.zeros(data.shape, dtype=np.uint8)
                flood[valid & (data >= threshold_m)] = 1
                flood[~valid] = 255

                dst.write(flood, 1, window=window)

                del data, flood
                gc.collect()

    logger.info("  Model mask: %s", output_path.name)
    return output_path


# ═══════════════════════════════════════════════════════════════════════════
# Core: Reproject & align rasters
# ═══════════════════════════════════════════════════════════════════════════
def align_raster_to_reference(
    src_path: Path,
    ref_path: Path,
    output_path: Path,
) -> Path:
    """
    Reproject dan resample src_path agar match CRS, extent, dan resolusi ref_path.
    Menggunakan gdalwarp via subprocess.
    """
    import subprocess
    import rasterio

    with rasterio.open(ref_path) as ref:
        bounds = ref.bounds
        res_x, res_y = ref.res
        crs = ref.crs.to_string()

    output_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        "gdalwarp",
        "-overwrite",
        "-t_srs", crs,
        "-te", str(bounds.left), str(bounds.bottom), str(bounds.right), str(bounds.top),
        "-tr", str(res_x), str(res_y),
        "-r", "nearest",
        "-co", "COMPRESS=LZW",
        str(src_path),
        str(output_path),
    ]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"gdalwarp align gagal: {result.stderr}")

    logger.info("  Aligned: %s → %s", src_path.name, output_path.name)
    return output_path


# ═══════════════════════════════════════════════════════════════════════════
# Core: Hitung metrik validasi (block-wise)
# ═══════════════════════════════════════════════════════════════════════════
def compute_validation_metrics(
    model_mask_path: Path,
    reference_mask_path: Path,
    chunk_size: int = CHUNK_SIZE,
) -> FloodValidationMetrics:
    """
    Hitung metrik validasi genangan secara block-wise (hemat memori).

    Kedua input harus sudah ter-align (CRS, extent, resolusi sama).
    Nilai: 1=flood, 0=dry, 255=nodata.
    """
    import rasterio
    from rasterio.windows import Window

    logger.info("Hitung metrik validasi (block-wise) …")
    logger.info("  Model : %s", model_mask_path.name)
    logger.info("  Ref   : %s", reference_mask_path.name)

    metrics = FloodValidationMetrics()

    with rasterio.open(model_mask_path) as model_ds, \
         rasterio.open(reference_mask_path) as ref_ds:

        # Validasi dimensi
        if (model_ds.width != ref_ds.width) or (model_ds.height != ref_ds.height):
            raise ValueError(
                f"Dimensi tidak cocok: model ({model_ds.width}×{model_ds.height}) "
                f"vs ref ({ref_ds.width}×{ref_ds.height}). "
                f"Gunakan align_raster_to_reference() dulu."
            )

        ncols = model_ds.width
        nrows = model_ds.height

        for row_off in range(0, nrows, chunk_size):
            win_h = min(chunk_size, nrows - row_off)
            window = Window(0, row_off, ncols, win_h)

            mod = model_ds.read(1, window=window)
            ref = ref_ds.read(1, window=window)

            # Mask: hanya piksel valid di kedua raster
            valid = (mod != 255) & (ref != 255)

            mod_v = mod[valid].astype(bool)
            ref_v = ref[valid].astype(bool)

            metrics.hits += int(np.sum(mod_v & ref_v))
            metrics.misses += int(np.sum(~mod_v & ref_v))
            metrics.false_alarms += int(np.sum(mod_v & ~ref_v))
            metrics.correct_negatives += int(np.sum(~mod_v & ~ref_v))
            metrics.total_valid_pixels += int(np.sum(valid))

            del mod, ref, mod_v, ref_v, valid
            gc.collect()

    logger.info("  Contingency table:")
    logger.info("    Hits=%d, Misses=%d, FA=%d, CN=%d",
                metrics.hits, metrics.misses, metrics.false_alarms, metrics.correct_negatives)
    logger.info("  POD=%.4f  FAR=%.4f  CSI=%.4f  F1=%.4f  Bias=%.4f",
                metrics.pod, metrics.far, metrics.csi, metrics.f1, metrics.bias)

    return metrics


# ═══════════════════════════════════════════════════════════════════════════
# Convenience: generate validation map (visual difference)
# ═══════════════════════════════════════════════════════════════════════════
def generate_validation_map(
    model_mask_path: Path,
    reference_mask_path: Path,
    output_path: Path,
) -> Path:
    """
    Buat raster kategori validasi:
      0 = True Negative (kedua dry)
      1 = Hit / True Positive (kedua flood)
      2 = Miss / False Negative (model dry, ref flood)
      3 = False Alarm (model flood, ref dry)
      255 = NoData
    """
    import rasterio
    from rasterio.windows import Window

    logger.info("Generate validation map …")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with rasterio.open(model_mask_path) as model_ds:
        profile = model_ds.profile.copy()
        profile.update(dtype="uint8", count=1, compress="lzw", nodata=255)
        ncols, nrows = model_ds.width, model_ds.height

        with rasterio.open(reference_mask_path) as ref_ds, \
             rasterio.open(output_path, "w", **profile) as dst:

            for row_off in range(0, nrows, CHUNK_SIZE):
                win_h = min(CHUNK_SIZE, nrows - row_off)
                window = Window(0, row_off, ncols, win_h)

                mod = model_ds.read(1, window=window)
                ref = ref_ds.read(1, window=window)

                result = np.full(mod.shape, 255, dtype=np.uint8)
                valid = (mod != 255) & (ref != 255)

                # True Negative
                result[valid & (mod == 0) & (ref == 0)] = 0
                # Hit
                result[valid & (mod == 1) & (ref == 1)] = 1
                # Miss
                result[valid & (mod == 0) & (ref == 1)] = 2
                # False Alarm
                result[valid & (mod == 1) & (ref == 0)] = 3

                dst.write(result, 1, window=window)

                del mod, ref, result
                gc.collect()

    logger.info("  Validation map: %s", output_path.name)
    return output_path


# ═══════════════════════════════════════════════════════════════════════════
# Summary
# ═══════════════════════════════════════════════════════════════════════════
def save_validation_summary(
    event_id: str,
    metrics: FloodValidationMetrics,
    output_dir: Path,
    reference_source: str = "unknown",
) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)

    summary = {
        "event_id": event_id,
        "pipeline_step": "04_sar_validate",
        "reference_source": reference_source,
        "depth_threshold_m": DEPTH_THRESHOLD_M,
        "backscatter_threshold_db": BACKSCATTER_THRESHOLD_DB,
        **metrics.summary_dict(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    out_path = output_dir / f"validation_summary_{event_id}.json"
    with open(out_path, "w") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)

    logger.info("Validation summary: %s", out_path)
    return out_path


# ═══════════════════════════════════════════════════════════════════════════
# Main
# ═══════════════════════════════════════════════════════════════════════════
def main(
    event_id: str,
    sar_path: Optional[Path] = None,
    reference_mask_path: Optional[Path] = None,
    model_depth_path: Optional[Path] = None,
) -> None:
    logger.info("=" * 70)
    logger.info("Pipeline 04 – SAR-Based Flood Validation")
    logger.info("Event ID: %s", event_id)
    logger.info("=" * 70)

    config = load_config()
    event_meta = load_event_meta(event_id)

    # Directories
    depth_dir = OUTPUT_DIR / "flood_depth" / event_id
    validation_dir = OUTPUT_DIR / "validation" / event_id
    validation_dir.mkdir(parents=True, exist_ok=True)

    # --- Step 1: Siapkan model flood mask ---
    logger.info("─" * 50)
    logger.info("STEP 1/4: Buat model flood mask")

    max_depth_tif = model_depth_path
    if not max_depth_tif or not max_depth_tif.exists():
        candidate_file = depth_dir / f"max_depth_{event_id}.tif"
        if candidate_file.exists():
            max_depth_tif = candidate_file
        else:
            # Cari file depth apapun
            depth_candidates = list(depth_dir.glob("*.tif"))
            if depth_candidates:
                max_depth_tif = depth_candidates[0]
                logger.info("  Gunakan: %s", max_depth_tif.name)
            else:
                logger.warning("Tidak ada file depth ditemukan di %s", depth_dir)
                logger.warning("Simpan summary kosong (validasi dilewati).")
                metrics = FloodValidationMetrics()
                save_validation_summary(event_id, metrics, validation_dir, "none (no model depth)")
                gc.collect()
                logger.info("Pipeline 04 selesai (tanpa validasi). ⚠")
                return

    model_mask = model_to_flood_mask(
        max_depth_tif,
        validation_dir / "model_flood_mask.tif",
    )
    gc.collect()

    # --- Step 2: Siapkan reference flood mask ---
    logger.info("─" * 50)
    logger.info("STEP 2/4: Siapkan reference flood mask")

    ref_source = "none"

    if reference_mask_path and reference_mask_path.exists():
        # Gunakan mask referensi yang sudah ada
        ref_mask = reference_mask_path
        ref_source = "user-provided"
        logger.info("  Reference mask (provided): %s", ref_mask)

    elif sar_path and sar_path.exists():
        # Proses SAR → flood mask
        ref_mask_raw = validation_dir / "sar_flood_mask_raw.tif"
        sar_to_flood_mask(sar_path, ref_mask_raw)

        # Align ke grid model
        ref_mask = validation_dir / "sar_flood_mask_aligned.tif"
        align_raster_to_reference(ref_mask_raw, model_mask, ref_mask)
        ref_source = f"Sentinel-1 GRD ({sar_path.name})"
        gc.collect()

    else:
        logger.warning(
            "Tidak ada data SAR/referensi. Validasi dilewati.\n"
            "  Gunakan --sar-path <file.tif> atau --reference-mask <mask.tif>"
        )
        # Simpan summary kosong
        metrics = FloodValidationMetrics()
        save_validation_summary(event_id, metrics, validation_dir, "none (skipped)")
        gc.collect()
        logger.info("Pipeline 04 selesai (tanpa validasi). ⚠")
        return

    # --- Step 3: Hitung metrik ---
    logger.info("─" * 50)
    logger.info("STEP 3/4: Hitung metrik validasi")
    metrics = compute_validation_metrics(model_mask, ref_mask)
    gc.collect()

    # --- Step 4: Generate validation map & summary ---
    logger.info("─" * 50)
    logger.info("STEP 4/4: Generate validation map & summary")

    generate_validation_map(
        model_mask, ref_mask,
        validation_dir / "validation_map.tif",
    )

    save_validation_summary(event_id, metrics, validation_dir, ref_source)

    gc.collect()
    logger.info("=" * 70)
    logger.info("Pipeline 04 selesai. ✓")
    logger.info("  POD=%.4f  FAR=%.4f  CSI=%.4f  F1=%.4f", metrics.pod, metrics.far, metrics.csi, metrics.f1)
    logger.info("=" * 70)


# ═══════════════════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Pipeline 04 – Validasi genangan RRI vs SAR / referensi",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
        Contoh:
          python 04_sar_validate.py --event-id SIKLON-SENYAR-2025-11
          python 04_sar_validate.py --event-id SIKLON-SENYAR-2025-11 --sar-path data/S1_flood.tif
          python 04_sar_validate.py --event-id SIKLON-SENYAR-2025-11 --reference-mask data/ref_mask.tif
        """),
    )
    parser.add_argument("--event-id", required=True, help="ID kejadian banjir")
    parser.add_argument("--model-depth", type=Path, default=None,
                        help="Path ke GeoTIFF depth model RRI (override)")
    parser.add_argument("--sar-path", type=Path, default=None,
                        help="Path ke Sentinel-1 GRD (VV, dB) untuk buat flood mask")
    parser.add_argument("--reference-mask", type=Path, default=None,
                        help="Path ke binary flood mask referensi (1=flood, 0=dry)")
    parser.add_argument("--depth-threshold", type=float, default=DEPTH_THRESHOLD_M,
                        help=f"Min depth model dianggap genangan (m, default {DEPTH_THRESHOLD_M})")
    parser.add_argument("--sar-threshold", type=float, default=BACKSCATTER_THRESHOLD_DB,
                        help=f"Threshold backscatter SAR (dB, default {BACKSCATTER_THRESHOLD_DB})")

    args = parser.parse_args()

    if args.depth_threshold != DEPTH_THRESHOLD_M:
        DEPTH_THRESHOLD_M = args.depth_threshold
    if args.sar_threshold != BACKSCATTER_THRESHOLD_DB:
        BACKSCATTER_THRESHOLD_DB = args.sar_threshold

    try:
        main(args.event_id, sar_path=args.sar_path,
             reference_mask_path=args.reference_mask,
             model_depth_path=args.model_depth)
    except KeyboardInterrupt:
        logger.info("Dibatalkan oleh pengguna.")
        sys.exit(130)
    except Exception as exc:
        logger.exception("Pipeline 04 gagal: %s", exc)
        sys.exit(1)
    finally:
        gc.collect()
