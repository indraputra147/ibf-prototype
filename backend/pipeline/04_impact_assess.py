"""
Pipeline Step 04 – Impact Assessment
=======================================
Placeholder – akan diisi dengan:
  • Overlay flood-depth raster × batas desa (admin boundary)
  • Zonal statistics: kedalaman rata-rata & maks per desa
  • Overlay × WorldPop → estimasi populasi terpapar
  • Klasifikasi tier alert (WASPADA / SIAGA / AWAS) per desa
  • Output: GeoJSON villages_impact

Dependensi: geopandas, rasterstats (instal manual).
"""

from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent.parent / "data"

ALERT_THRESHOLDS = [
    {"tier": 3, "label": "AWAS",    "min_depth": 1.0},
    {"tier": 2, "label": "SIAGA",   "min_depth": 0.5},
    {"tier": 1, "label": "WASPADA", "min_depth": 0.1},
]


def classify_alert(depth_m: float) -> dict:
    """Assign alert tier based on flood depth."""
    for t in ALERT_THRESHOLDS:
        if depth_m >= t["min_depth"]:
            return {"tier": t["tier"], "label": t["label"]}
    return {"tier": 0, "label": "AMAN"}


def compute_zonal_stats(flood_raster: str, admin_geojson: str):
    """Compute mean/max flood depth per admin polygon."""
    raise NotImplementedError


def estimate_exposed_population(flood_raster: str, pop_raster: str, admin_geojson: str):
    """Count population in flooded cells per admin unit."""
    raise NotImplementedError


def run_impact_assessment(flood_raster: str, admin_path: str, pop_raster: str, output_path: str):
    """Full impact assessment pipeline."""
    raise NotImplementedError


if __name__ == "__main__":
    # Demo classify
    for d in [0.05, 0.3, 0.7, 1.5]:
        r = classify_alert(d)
        print(f"[04] depth={d}m → {r['label']} (tier {r['tier']})")
