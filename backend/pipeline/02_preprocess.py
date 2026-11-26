"""
Pipeline Step 02 – Pre-processing
===================================
Placeholder – akan diisi dengan:
  • Resampling / reprojeksi raster ke grid seragam
  • Clipping raster ke AOI (bbox)
  • Gap-filling curah hujan (interpolasi temporal)
  • Menyiapkan DEM conditioning (sink-fill)

Dependensi ringan: rasterio, numpy (akan diinstal manual).
"""

from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent.parent / "data"


def resample_to_grid(input_raster: str, target_res: float = 0.001):
    """Resample raster to uniform grid resolution."""
    raise NotImplementedError


def clip_to_aoi(input_raster: str, bbox: list):
    """Clip raster to bounding box."""
    raise NotImplementedError


def fill_dem_sinks(dem_path: str):
    """Condition DEM – fill sinks for hydrological modelling."""
    raise NotImplementedError


if __name__ == "__main__":
    print("[02] preprocess – placeholder, belum diimplementasi.")
