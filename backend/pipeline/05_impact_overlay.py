#!/usr/bin/env python3
"""
Pipeline Step 05 – Impact Overlay & Lead Time Estimation
==========================================================
Overlay genangan RRI dengan data:
  • Populasi (WorldPop / BPS)
  • Jaringan jalan (OSM)
  • Batas administrasi desa

Output:
  • Jumlah penduduk terdampak per desa
  • Ruas jalan terendam per desa
  • Alert tier (WASPADA / SIAGA / AWAS) per desa
  • Estimasi lead time (jam dari threshold exceedance → onset banjir)
  • GeoJSON villages_impact

CLI: python 05_impact_overlay.py --event-id SIKLON-SENYAR-2025-11

Dependensi: rasterio, geopandas, numpy, shapely, pyyaml
"""

from __future__ import annotations

import argparse
import gc
import json
import logging
import sys
import textwrap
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
logger = logging.getLogger("05_impact_overlay")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
NODATA_VALUE = -9999.0
CHUNK_SIZE = 512
DEPTH_THRESHOLD_M = 0.05       # min depth dianggap genangan

# Alert tiers (dari settings.yaml)
ALERT_TIERS = [
    {"tier": 3, "label": "AWAS",    "color": "#F44336", "min_depth": 1.0,
     "action": "Evakuasi segera ke titik kumpul"},
    {"tier": 2, "label": "SIAGA",   "color": "#FF9800", "min_depth": 0.5,
     "action": "Siapkan barang penting, siaga evakuasi"},
    {"tier": 1, "label": "WASPADA", "color": "#FFC107", "min_depth": 0.1,
     "action": "Pantau info cuaca & tinggi muka air"},
]


# ═══════════════════════════════════════════════════════════════════════════
# Helper
# ═══════════════════════════════════════════════════════════════════════════
def load_config() -> dict:
    with open(CONFIG_PATH, "r") as f:
        return yaml.safe_load(f)


def load_event_meta(event_id: str) -> dict:
    meta_path = DATA_DIR / "sample_event" / "event_meta.json"
    with open(meta_path, "r") as f:
        return json.load(f)


def classify_alert(depth_m: float) -> dict:
    """Assign alert tier berdasarkan kedalaman genangan."""
    for t in ALERT_TIERS:
        if depth_m >= t["min_depth"]:
            return {"tier": t["tier"], "label": t["label"],
                    "color": t["color"], "action": t["action"]}
    return {"tier": 0, "label": "AMAN", "color": "#4CAF50",
            "action": "Tidak ada tindakan khusus"}


# ═══════════════════════════════════════════════════════════════════════════
# Core: Zonal statistics – flood depth per village polygon
# ═══════════════════════════════════════════════════════════════════════════
def compute_zonal_flood_stats(
    flood_depth_path: Path,
    admin_gdf: "geopandas.GeoDataFrame",
) -> "geopandas.GeoDataFrame":
    """
    Hitung statistik genangan per polygon desa:
      - flood_depth_max: kedalaman maksimum
      - flood_depth_mean: kedalaman rata-rata (hanya piksel genangan)
      - flood_area_pct: persentase area tergenang

    Menggunakan rasterio.mask per polygon (hemat memori: satu polygon per waktu).
    """
    import rasterio
    from rasterio.mask import mask as rio_mask
    from shapely.geometry import mapping

    logger.info("Hitung zonal flood stats untuk %d polygon …", len(admin_gdf))

    depth_max_list = []
    depth_mean_list = []
    area_pct_list = []

    with rasterio.open(flood_depth_path) as src:
        raster_crs = src.crs

        # Reproject admin ke CRS raster jika perlu
        if admin_gdf.crs and str(admin_gdf.crs) != str(raster_crs):
            admin_gdf = admin_gdf.to_crs(raster_crs)
            logger.info("  Admin polygons reprojected ke %s", raster_crs)

        for idx, row in admin_gdf.iterrows():
            geom = row.geometry
            if geom is None or geom.is_empty:
                depth_max_list.append(0.0)
                depth_mean_list.append(0.0)
                area_pct_list.append(0.0)
                continue

            try:
                out_image, _ = rio_mask(
                    src,
                    [mapping(geom)],
                    crop=True,
                    all_touched=True,
                    nodata=NODATA_VALUE,
                )
                data = out_image[0].astype(np.float32)
                valid = (data != NODATA_VALUE) & ~np.isnan(data)
                flooded = valid & (data >= DEPTH_THRESHOLD_M)

                if np.any(flooded):
                    depth_max_list.append(float(np.max(data[flooded])))
                    depth_mean_list.append(float(np.mean(data[flooded])))
                    area_pct_list.append(float(np.sum(flooded) / max(np.sum(valid), 1) * 100))
                else:
                    depth_max_list.append(0.0)
                    depth_mean_list.append(0.0)
                    area_pct_list.append(0.0)

            except Exception as e:
                logger.debug("  Polygon %s error: %s", idx, e)
                depth_max_list.append(0.0)
                depth_mean_list.append(0.0)
                area_pct_list.append(0.0)

            if (idx + 1) % 50 == 0:
                gc.collect()

    admin_gdf = admin_gdf.copy()
    admin_gdf["flood_depth_max"] = depth_max_list
    admin_gdf["flood_depth_mean"] = depth_mean_list
    admin_gdf["flood_area_pct"] = area_pct_list

    logger.info("  Desa tergenang: %d / %d",
                sum(1 for d in depth_max_list if d > DEPTH_THRESHOLD_M), len(admin_gdf))
    return admin_gdf


# ═══════════════════════════════════════════════════════════════════════════
# Core: Overlay genangan × populasi
# ═══════════════════════════════════════════════════════════════════════════
def compute_exposed_population(
    flood_depth_path: Path,
    pop_raster_path: Path,
    admin_gdf: "geopandas.GeoDataFrame",
) -> "geopandas.GeoDataFrame":
    """
    Hitung jumlah populasi terpapar genangan per desa.
    Overlay flood_depth ≥ threshold × population raster.

    Jika pop_raster tidak tersedia, gunakan estimasi dari data atribut desa.
    """
    import rasterio
    from rasterio.mask import mask as rio_mask
    from rasterio.warp import reproject, Resampling
    from shapely.geometry import mapping

    logger.info("Hitung exposed population …")

    pop_exposed_list = []

    if not pop_raster_path.exists():
        logger.warning("  Pop raster tidak tersedia: %s", pop_raster_path)
        logger.info("  Gunakan estimasi dari flood_area_pct × populasi desa")

        for _, row in admin_gdf.iterrows():
            # Estimasi: pop_exposed ∝ flood_area_pct
            desa_pop = row.get("populasi", row.get("pop_exposed", 0))
            flood_pct = row.get("flood_area_pct", 0)
            pop_exposed_list.append(int(desa_pop * flood_pct / 100))

        admin_gdf = admin_gdf.copy()
        admin_gdf["pop_exposed"] = pop_exposed_list
        return admin_gdf

    with rasterio.open(flood_depth_path) as depth_ds, \
         rasterio.open(pop_raster_path) as pop_ds:

        for idx, row in admin_gdf.iterrows():
            geom = row.geometry
            if geom is None or geom.is_empty:
                pop_exposed_list.append(0)
                continue

            try:
                # Mask depth
                depth_data, depth_tf = rio_mask(
                    depth_ds, [mapping(geom)], crop=True,
                    all_touched=True, nodata=NODATA_VALUE,
                )
                depth_arr = depth_data[0].astype(np.float32)

                # Mask population
                pop_data, _ = rio_mask(
                    pop_ds, [mapping(geom)], crop=True,
                    all_touched=True, nodata=-1,
                )
                pop_arr = pop_data[0].astype(np.float32)

                # Resample pop ke ukuran depth jika berbeda
                if pop_arr.shape != depth_arr.shape:
                    from scipy.ndimage import zoom
                    factors = (depth_arr.shape[0] / pop_arr.shape[0],
                               depth_arr.shape[1] / pop_arr.shape[1])
                    pop_arr = zoom(pop_arr, factors, order=1)
                    # Clip ke ukuran depth
                    pop_arr = pop_arr[:depth_arr.shape[0], :depth_arr.shape[1]]

                # Hitung populasi di area tergenang
                flooded = (depth_arr >= DEPTH_THRESHOLD_M) & (depth_arr != NODATA_VALUE)
                valid_pop = (pop_arr > 0) & ~np.isnan(pop_arr)

                exposed = int(np.sum(pop_arr[flooded & valid_pop]))
                pop_exposed_list.append(exposed)

            except Exception as e:
                logger.debug("  Pop overlay polygon %s error: %s", idx, e)
                pop_exposed_list.append(0)

            if (idx + 1) % 50 == 0:
                gc.collect()

    admin_gdf = admin_gdf.copy()
    admin_gdf["pop_exposed"] = pop_exposed_list
    logger.info("  Total populasi terpapar: %d", sum(pop_exposed_list))
    return admin_gdf


# ═══════════════════════════════════════════════════════════════════════════
# Core: Overlay genangan × jalan (OSM)
# ═══════════════════════════════════════════════════════════════════════════
def compute_road_impact(
    flood_depth_path: Path,
    road_gdf: Optional["geopandas.GeoDataFrame"],
    admin_gdf: "geopandas.GeoDataFrame",
) -> "geopandas.GeoDataFrame":
    """
    Hitung panjang jalan terendam per desa (km).
    Overlay jaringan jalan (OSM linestring) × area genangan.
    """
    import geopandas as gpd

    logger.info("Hitung road impact …")

    if road_gdf is None or road_gdf.empty:
        logger.warning("  Data jalan tidak tersedia, skip road impact.")
        admin_gdf = admin_gdf.copy()
        admin_gdf["road_flooded_km"] = 0.0
        return admin_gdf

    # Buat flood polygon dari raster (threshold)
    flood_poly = _raster_to_polygon(flood_depth_path, DEPTH_THRESHOLD_M)

    if flood_poly is None or flood_poly.is_empty:
        admin_gdf = admin_gdf.copy()
        admin_gdf["road_flooded_km"] = 0.0
        return admin_gdf

    road_flooded_list = []
    for _, row in admin_gdf.iterrows():
        geom = row.geometry
        if geom is None or geom.is_empty:
            road_flooded_list.append(0.0)
            continue

        # Jalan di dalam desa ini
        roads_in_desa = road_gdf[road_gdf.intersects(geom)]
        if roads_in_desa.empty:
            road_flooded_list.append(0.0)
            continue

        # Potong jalan dengan area genangan
        flooded_roads = roads_in_desa.intersection(flood_poly)
        total_km = flooded_roads.length.sum() / 1000.0  # m → km
        road_flooded_list.append(round(total_km, 2))

    admin_gdf = admin_gdf.copy()
    admin_gdf["road_flooded_km"] = road_flooded_list
    logger.info("  Total jalan terendam: %.1f km", sum(road_flooded_list))
    return admin_gdf


def _raster_to_polygon(
    raster_path: Path,
    threshold: float,
) -> Optional["shapely.geometry.MultiPolygon"]:
    """Konversi raster → polygon area genangan di atas threshold."""
    try:
        import rasterio
        from rasterio.features import shapes
        from shapely.geometry import shape, MultiPolygon
        from shapely.ops import unary_union

        with rasterio.open(raster_path) as src:
            data = src.read(1)
            mask = (data >= threshold) & (data != NODATA_VALUE) & ~np.isnan(data)

            polys = []
            for geom_dict, val in shapes(mask.astype(np.uint8), transform=src.transform):
                if val == 1:
                    polys.append(shape(geom_dict))

            if polys:
                return unary_union(polys)
            return None

    except Exception as e:
        logger.warning("  raster_to_polygon error: %s", e)
        return None


# ═══════════════════════════════════════════════════════════════════════════
# Core: Estimasi lead time
# ═══════════════════════════════════════════════════════════════════════════
def estimate_lead_time(
    rainfall_dir: Path,
    flood_depth_dir: Path,
    admin_gdf: "geopandas.GeoDataFrame",
    threshold_info: Optional[dict] = None,
    event_meta: Optional[dict] = None,
) -> "geopandas.GeoDataFrame":
    """
    Estimasi lead time per desa:
      lead_time_h = jam antara threshold exceedance curah hujan
                    hingga onset genangan (depth ≥ threshold)

    Metode:
      1. Cari timestep pertama rainfall melebihi threshold (P99)
      2. Cari timestep pertama depth ≥ threshold di setiap desa
      3. lead_time = t_onset - t_exceedance

    Jika data timestep tidak tersedia, gunakan estimasi
    berdasarkan posisi relatif desa terhadap outlet.
    """
    logger.info("Estimasi lead time per desa …")

    admin_gdf = admin_gdf.copy()

    # Coba cari timestep-based lead time
    rain_files = sorted(rainfall_dir.glob("*.tif")) if rainfall_dir.exists() else []
    depth_files = sorted(flood_depth_dir.glob("depth_*.tif")) if flood_depth_dir.exists() else []

    if rain_files and depth_files and threshold_info:
        threshold_mm = threshold_info.get("threshold_mm_hr", 20.0)
        lead_times = _compute_timestep_lead_time(
            rain_files, depth_files, admin_gdf, threshold_mm,
        )
        admin_gdf["lead_time_h"] = lead_times
    else:
        # Fallback: estimasi berdasarkan kedalaman & jarak ke outlet
        logger.info("  Data timestep tidak lengkap, gunakan estimasi sederhana.")
        lead_times = []
        for _, row in admin_gdf.iterrows():
            depth = row.get("flood_depth_max", 0)
            if depth >= 1.0:
                lt = max(6, 12)   # AWAS: lead time pendek
            elif depth >= 0.5:
                lt = max(12, 24)  # SIAGA: lead time sedang
            elif depth >= 0.1:
                lt = max(24, 48)  # WASPADA: lead time panjang
            else:
                lt = 72           # Tidak tergenang signifikan
            lead_times.append(lt)

        admin_gdf["lead_time_h"] = lead_times

    logger.info("  Lead time range: %d – %d jam",
                min(lead_times) if lead_times else 0,
                max(lead_times) if lead_times else 0)
    return admin_gdf


def _compute_timestep_lead_time(
    rain_files: list[Path],
    depth_files: list[Path],
    admin_gdf: "geopandas.GeoDataFrame",
    threshold_mm: float,
) -> list[int]:
    """Hitung lead time per desa berdasarkan timestep rainfall & depth."""
    import rasterio
    from rasterio.mask import mask as rio_mask
    from shapely.geometry import mapping

    # Cari timestep pertama rainfall > threshold (spatial mean di DAS)
    rain_exceedance_step = None
    for i, rf in enumerate(rain_files):
        with rasterio.open(rf) as src:
            data = src.read(1)
            valid = (data != NODATA_VALUE) & ~np.isnan(data) & (data >= 0)
            if np.any(valid):
                mean_rain = float(np.mean(data[valid]))
                if mean_rain >= threshold_mm:
                    rain_exceedance_step = i
                    break

    if rain_exceedance_step is None:
        rain_exceedance_step = 0

    lead_times: list[int] = []

    for _, row in admin_gdf.iterrows():
        geom = row.geometry
        onset_step = len(depth_files)  # default: tidak onset

        if geom is not None and not geom.is_empty:
            for j, df in enumerate(depth_files):
                try:
                    with rasterio.open(df) as src:
                        data, _ = rio_mask(src, [mapping(geom)], crop=True,
                                           all_touched=True, nodata=NODATA_VALUE)
                        arr = data[0]
                        valid = (arr != NODATA_VALUE) & ~np.isnan(arr)
                        if np.any(valid) and float(np.max(arr[valid])) >= DEPTH_THRESHOLD_M:
                            onset_step = j
                            break
                except Exception:
                    continue

        # Lead time = (onset - exceedance) timesteps × 1 jam
        lt = max(1, onset_step - rain_exceedance_step)
        lead_times.append(lt)

        gc.collect()

    return lead_times


# ═══════════════════════════════════════════════════════════════════════════
# Assemble: GeoJSON output
# ═══════════════════════════════════════════════════════════════════════════
def assemble_impact_geojson(
    admin_gdf: "geopandas.GeoDataFrame",
    event_id: str,
    output_path: Path,
) -> Path:
    """
    Assign alert tier & aksi, lalu simpan sebagai GeoJSON.
    """
    import geopandas as gpd

    logger.info("Assemble impact GeoJSON …")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    admin_gdf = admin_gdf.copy()

    # Assign alert tier
    alert_tiers = []
    alert_labels = []
    alert_colors = []
    actions = []

    for _, row in admin_gdf.iterrows():
        depth = row.get("flood_depth_max", 0)
        alert = classify_alert(depth)
        alert_tiers.append(alert["tier"])
        alert_labels.append(alert["label"])
        alert_colors.append(alert["color"])
        actions.append(alert["action"])

    admin_gdf["alert_tier"] = alert_tiers
    admin_gdf["alert_label"] = alert_labels
    admin_gdf["alert_color"] = alert_colors
    admin_gdf["action"] = actions

    # Rename kolom untuk konsistensi
    rename_map = {
        "flood_depth_max": "flood_depth_m",
    }
    for old, new in rename_map.items():
        if old in admin_gdf.columns and new not in admin_gdf.columns:
            admin_gdf = admin_gdf.rename(columns={old: new})

    # Filter: hanya desa tergenang
    flooded = admin_gdf[admin_gdf.get("flood_depth_m", admin_gdf.get("flood_depth_max", 0)) > DEPTH_THRESHOLD_M]

    # Reproject ke WGS84 untuk GeoJSON
    if flooded.crs and str(flooded.crs) != "EPSG:4326":
        flooded = flooded.to_crs("EPSG:4326")

    # Simpan
    flooded.to_file(output_path, driver="GeoJSON")
    logger.info("  Impact GeoJSON: %s (%d desa terdampak)", output_path.name, len(flooded))

    # Simpan juga full (termasuk desa aman)
    full_path = output_path.parent / output_path.name.replace(".geojson", "_full.geojson")
    if admin_gdf.crs and str(admin_gdf.crs) != "EPSG:4326":
        admin_gdf = admin_gdf.to_crs("EPSG:4326")
    admin_gdf.to_file(full_path, driver="GeoJSON")

    return output_path


# ═══════════════════════════════════════════════════════════════════════════
# Fallback: use sample data
# ═══════════════════════════════════════════════════════════════════════════
def load_or_create_admin_gdf(
    admin_path: Optional[Path] = None,
) -> "geopandas.GeoDataFrame":
    """
    Load admin boundary GeoDataFrame.
    Fallback ke villages_impact.geojson sampel jika tidak tersedia.
    """
    import geopandas as gpd

    if admin_path and admin_path.exists():
        logger.info("Load admin boundary: %s", admin_path)
        return gpd.read_file(admin_path)

    # Fallback: pakai sampel GeoJSON
    sample_path = DATA_DIR / "sample_event" / "villages_impact.geojson"
    if sample_path.exists():
        logger.info("Gunakan sampel villages_impact.geojson sebagai admin boundary")
        return gpd.read_file(sample_path)

    raise FileNotFoundError("Tidak ada data admin boundary / villages.")


# ═══════════════════════════════════════════════════════════════════════════
# Summary
# ═══════════════════════════════════════════════════════════════════════════
def save_impact_summary(
    event_id: str,
    admin_gdf: "geopandas.GeoDataFrame",
    output_dir: Path,
) -> Path:
    alert_summary = {"AWAS": 0, "SIAGA": 0, "WASPADA": 0}
    for _, row in admin_gdf.iterrows():
        label = row.get("alert_label", "")
        if label in alert_summary:
            alert_summary[label] += 1

    total_pop = int(admin_gdf.get("pop_exposed", [0]).sum())
    total_road_km = float(admin_gdf.get("road_flooded_km", [0]).sum())

    summary = {
        "event_id": event_id,
        "pipeline_step": "05_impact_overlay",
        "total_villages_affected": int(sum(alert_summary.values())),
        "alert_summary": alert_summary,
        "total_pop_exposed": total_pop,
        "total_road_flooded_km": round(total_road_km, 2),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    out_path = output_dir / f"impact_summary_{event_id}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)

    logger.info("Impact summary: %s", out_path)
    return out_path


# ═══════════════════════════════════════════════════════════════════════════
# Main
# ═══════════════════════════════════════════════════════════════════════════
def main(
    event_id: str,
    admin_path: Optional[Path] = None,
    pop_raster_path: Optional[Path] = None,
    road_path: Optional[Path] = None,
) -> None:
    logger.info("=" * 70)
    logger.info("Pipeline 05 – Impact Overlay & Lead Time")
    logger.info("Event ID: %s", event_id)
    logger.info("=" * 70)

    config = load_config()
    event_meta = load_event_meta(event_id)

    # Directories
    depth_dir = OUTPUT_DIR / "flood_depth" / event_id
    rainfall_dir = OUTPUT_DIR / "rainfall" / event_id
    impact_dir = OUTPUT_DIR / "impact" / event_id
    impact_dir.mkdir(parents=True, exist_ok=True)

    # Cari max depth raster
    max_depth_tif = depth_dir / f"max_depth_{event_id}.tif"
    if not max_depth_tif.exists():
        candidates = sorted(depth_dir.glob("*.tif")) if depth_dir.exists() else []
        if candidates:
            max_depth_tif = candidates[0]
        else:
            logger.warning("Tidak ada depth raster. Gunakan data sampel.")
            max_depth_tif = None

    # Cari threshold info
    threshold_info = None
    acq_summary = rainfall_dir / f"acquisition_summary_{event_id}.json"
    if acq_summary.exists():
        with open(acq_summary) as f:
            threshold_info = json.load(f).get("threshold")

    # --- Step 1: Load admin boundary ---
    logger.info("─" * 50)
    logger.info("STEP 1/5: Load admin boundary")
    import geopandas as gpd

    admin_gdf = load_or_create_admin_gdf(admin_path)
    logger.info("  %d polygon admin", len(admin_gdf))
    gc.collect()

    # --- Step 2: Zonal flood stats ---
    logger.info("─" * 50)
    logger.info("STEP 2/5: Zonal flood statistics")

    if max_depth_tif and max_depth_tif.exists():
        admin_gdf = compute_zonal_flood_stats(max_depth_tif, admin_gdf)
    else:
        logger.warning("  Skip zonal stats (no depth raster). Gunakan data atribut existing.")
        if "flood_depth_m" in admin_gdf.columns:
            admin_gdf["flood_depth_max"] = admin_gdf["flood_depth_m"]
        else:
            admin_gdf["flood_depth_max"] = 0.0
        admin_gdf["flood_depth_mean"] = admin_gdf.get("flood_depth_max", 0.0)
        admin_gdf["flood_area_pct"] = 0.0
    gc.collect()

    # --- Step 3: Exposed population ---
    logger.info("─" * 50)
    logger.info("STEP 3/5: Exposed population")

    pop_path = pop_raster_path or (DATA_DIR / "population" / "worldpop_citarum.tif")
    if max_depth_tif and max_depth_tif.exists():
        admin_gdf = compute_exposed_population(max_depth_tif, pop_path, admin_gdf)
    else:
        if "pop_exposed" not in admin_gdf.columns:
            admin_gdf["pop_exposed"] = 0
    gc.collect()

    # --- Step 4: Road impact ---
    logger.info("─" * 50)
    logger.info("STEP 4/5: Road impact")

    road_gdf = None
    rp = road_path or (DATA_DIR / "osm" / "roads_citarum.geojson")
    if rp.exists():
        road_gdf = gpd.read_file(rp)
        logger.info("  %d segmen jalan", len(road_gdf))

    if max_depth_tif and max_depth_tif.exists():
        admin_gdf = compute_road_impact(max_depth_tif, road_gdf, admin_gdf)
    else:
        admin_gdf["road_flooded_km"] = 0.0
    gc.collect()

    # --- Step 5: Lead time & assemble ---
    logger.info("─" * 50)
    logger.info("STEP 5/5: Lead time & assemble GeoJSON")

    admin_gdf = estimate_lead_time(
        rainfall_dir, depth_dir, admin_gdf,
        threshold_info=threshold_info,
        event_meta=event_meta,
    )

    output_geojson = impact_dir / f"villages_impact_{event_id}.geojson"
    assemble_impact_geojson(admin_gdf, event_id, output_geojson)
    save_impact_summary(event_id, admin_gdf, impact_dir)

    # Also copy to sample_event for downstream pipeline
    sample_copy = DATA_DIR / "sample_event" / "villages_impact.geojson"
    if output_geojson.exists():
        import shutil
        shutil.copy2(output_geojson, sample_copy)
        logger.info("  Copied to: %s", sample_copy)

    gc.collect()
    logger.info("=" * 70)
    logger.info("Pipeline 05 selesai. ✓")
    logger.info("=" * 70)


# ═══════════════════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Pipeline 05 – Impact overlay (populasi, jalan, desa) & lead time",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
        Contoh:
          python 05_impact_overlay.py --event-id SIKLON-SENYAR-2025-11
          python 05_impact_overlay.py --event-id SIKLON-SENYAR-2025-11 --admin data/admin_desa.shp
        """),
    )
    parser.add_argument("--event-id", required=True, help="ID kejadian banjir")
    parser.add_argument("--admin", type=Path, default=None,
                        help="Path ke batas administrasi desa (SHP/GeoJSON)")
    parser.add_argument("--pop-raster", type=Path, default=None,
                        help="Path ke raster populasi (WorldPop GeoTIFF)")
    parser.add_argument("--road", type=Path, default=None,
                        help="Path ke jaringan jalan (OSM GeoJSON/SHP)")

    args = parser.parse_args()

    try:
        main(args.event_id, admin_path=args.admin,
             pop_raster_path=args.pop_raster, road_path=args.road)
    except KeyboardInterrupt:
        logger.info("Dibatalkan oleh pengguna.")
        sys.exit(130)
    except Exception as exc:
        logger.exception("Pipeline 05 gagal: %s", exc)
        sys.exit(1)
    finally:
        gc.collect()
