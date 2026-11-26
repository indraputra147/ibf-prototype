"""
Pipeline Step 03 – Flood Inundation Model (Simplified)
========================================================
Placeholder – akan diisi dengan:
  • Rainfall-runoff sederhana (SCS-CN atau GR4J)
  • Routing aliran (simplified 1D/raster-based)
  • Estimasi kedalaman genangan per grid cell
  • Output: flood_depth raster (GeoTIFF)

Target: model ringan agar bisa jalan di laptop 4 GB RAM.
"""

from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent.parent / "data"


def run_scs_cn_runoff(rainfall_mm: float, cn: float, area_km2: float) -> float:
    """
    Hitung runoff (mm) menggunakan metode SCS-CN.
    S = (25400 / CN) - 254
    Q = (P - 0.2*S)^2 / (P + 0.8*S)  jika P > 0.2*S, else 0
    """
    s = (25400.0 / cn) - 254.0
    ia = 0.2 * s
    if rainfall_mm <= ia:
        return 0.0
    q = (rainfall_mm - ia) ** 2 / (rainfall_mm + 0.8 * s)
    return q


def estimate_flood_depth(runoff_mm: float, cell_area_m2: float) -> float:
    """Very rough depth estimate – placeholder."""
    volume_m3 = (runoff_mm / 1000.0) * cell_area_m2
    # Assume flat spread over same area
    depth_m = volume_m3 / cell_area_m2
    return depth_m


def run_flood_model(dem_path: str, rainfall_path: str, output_path: str):
    """Full model run – not yet implemented."""
    raise NotImplementedError("Implementasi model banjir.")


if __name__ == "__main__":
    # Quick sanity check of SCS-CN formula
    q = run_scs_cn_runoff(rainfall_mm=185, cn=78, area_km2=100)
    print(f"[03] flood_model – SCS-CN demo: P=185mm, CN=78 → Q={q:.1f} mm")
