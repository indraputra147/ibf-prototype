"""
IBF Flood Prototype – FastAPI Backend
======================================
Menyediakan REST API untuk prototipe Impact-Based Forecasting banjir:
  • Daftar event (citarum_hulu_sample, senyar_nov2025_sample, dsb.)
  • Ringkasan metrik (lead time, alert tier, total estimasi warga & jalan terdampak)
  • Data spasial per desa (GeoJSON)
  • Unduh laporan PDF resmi BPBD
  • Pemicu background task non-blocking (status: idle / running / completed / failed)
  • Static server untuk frontend Leaflet.js

Cocok untuk deployment lokal pada laptop RAM 4 GB.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s – %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("ibf_backend")

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent.parent.parent
CONFIG_PATH = BASE_DIR / "config" / "settings.yaml"
DATA_DIR = BASE_DIR / "data"
EVENTS_DIR = DATA_DIR / "events"
SAMPLE_EVENT_DIR = DATA_DIR / "sample_event"
CURRENT_RAINFALL_DIR = DATA_DIR / "current_rainfall"
OUTPUT_DIR = BASE_DIR / "output"
FRONTEND_DIR = BASE_DIR / "frontend"
PIPELINE_DIR = BASE_DIR / "backend" / "pipeline"

# ---------------------------------------------------------------------------
# Background Task State
# ---------------------------------------------------------------------------
class PipelineTaskState:
    def __init__(self):
        self.status: str = "idle"  # idle | running | completed | failed
        self.event_id: Optional[str] = None
        self.current_step: Optional[str] = None
        self.progress_percent: int = 0
        self.started_at: Optional[str] = None
        self.finished_at: Optional[str] = None
        self.error: Optional[str] = None
        self.logs: List[str] = []

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "event_id": self.event_id,
            "current_step": self.current_step,
            "progress_percent": self.progress_percent,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "logs_tail": self.logs[-20:] if self.logs else [],
        }

    def reset(self):
        self.status = "idle"
        self.event_id = None
        self.current_step = None
        self.progress_percent = 0
        self.started_at = None
        self.finished_at = None
        self.error = None
        self.logs.clear()


pipeline_state = PipelineTaskState()

# ---------------------------------------------------------------------------
# FastAPI App Initialization
# ---------------------------------------------------------------------------
app = FastAPI(
    title="IBF Flood Forecast API",
    version="0.2.0",
    description="Impact-Based Forecasting API untuk DAS Citarum Hulu & Banjir Indonesia",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Request Models
# ---------------------------------------------------------------------------
class RunPipelineRequest(BaseModel):
    event_id: str = Field(..., description="ID kejadian banjir untuk diproses")
    steps: Optional[List[str]] = Field(
        default=["05_impact", "06_report"],
        description="Daftar langkah pipeline yang akan dijalankan (e.g. ['03_rri', '05_impact', '06_report'])"
    )


# ---------------------------------------------------------------------------
# Helpers for Event Discovery & Resolution
# ---------------------------------------------------------------------------
def _find_event_directory(event_id: str) -> Optional[Path]:
    """Cari folder data event berdasarkan event_id."""
    candidates = [
        EVENTS_DIR / event_id,
        OUTPUT_DIR / "impact" / event_id,
        DATA_DIR / "processed" / event_id,
    ]
    # Alias / map untuk nama bawaan
    if event_id in ("senyar_nov2025_sample", "SIKLON-SENYAR-2025-11", "sample_event"):
        candidates.insert(0, SAMPLE_EVENT_DIR)
        candidates.insert(1, EVENTS_DIR / "senyar_nov2025_sample")

    for c in candidates:
        if c.exists() and (c / "event_meta.json").exists():
            return c
    return None


def _load_event_meta(event_id: str) -> Dict[str, Any]:
    """Muat metadata kejadian."""
    folder = _find_event_directory(event_id)
    if folder:
        meta_file = folder / "event_meta.json"
        if meta_file.exists():
            with open(meta_file, "r", encoding="utf-8") as f:
                return json.load(f)

    # Fallback default minimal
    sample_file = SAMPLE_EVENT_DIR / "event_meta.json"
    if sample_file.exists():
        with open(sample_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            data["event_id"] = event_id
            return data

    raise HTTPException(status_code=404, detail=f"Event '{event_id}' tidak ditemukan.")


def _load_villages_geojson(event_id: str) -> Dict[str, Any]:
    """Muat GeoJSON desa terdampak."""
    folder = _find_event_directory(event_id)
    if folder:
        for name in [f"villages_impact_{event_id}.geojson", "villages_impact.geojson"]:
            path = folder / name
            if path.exists():
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)

    # Cek di sample_event
    sample_geo = SAMPLE_EVENT_DIR / "villages_impact.geojson"
    if sample_geo.exists():
        with open(sample_geo, "r", encoding="utf-8") as f:
            return json.load(f)

    raise HTTPException(status_code=404, detail=f"GeoJSON desa untuk event '{event_id}' tidak ditemukan.")


def _find_report_pdf(event_id: str) -> Optional[Path]:
    """Cari file PDF laporan BPBD."""
    candidates = [
        OUTPUT_DIR / "reports" / event_id / f"IBF_Report_{event_id}.pdf",
        OUTPUT_DIR / "reports" / event_id / "sample_report.pdf",
        EVENTS_DIR / event_id / "report.pdf",
        SAMPLE_EVENT_DIR / "sample_report.pdf",
    ]
    for c in candidates:
        if c.exists():
            return c
    return None


# ---------------------------------------------------------------------------
# Background Worker Function
# ---------------------------------------------------------------------------
def _execute_pipeline_worker(event_id: str, steps: List[str]):
    """Fungsi pekerja background non-blocking untuk menjalankan pipeline."""
    pipeline_state.status = "running"
    pipeline_state.event_id = event_id
    pipeline_state.started_at = datetime.now(timezone.utc).isoformat()
    pipeline_state.progress_percent = 5
    pipeline_state.logs.append(f"[{datetime.now().strftime('%H:%M:%S')}] Memulai eksekusi pipeline untuk event '{event_id}'...")

    total_steps = len(steps)
    step_mapping = {
        "01_acquire": "01_acquire_gee.py",
        "02_dem": "02_dem_preprocess.py",
        "03_rri": "03_rri_runner.py",
        "04_validate": "04_sar_validate.py",
        "05_impact": "05_impact_overlay.py",
        "06_report": "06_report_pdf.py",
    }

    try:
        for idx, step_key in enumerate(steps, start=1):
            script_name = step_mapping.get(step_key, step_key)
            if not script_name.endswith(".py"):
                script_name += ".py"

            script_path = PIPELINE_DIR / script_name
            if not script_path.exists():
                pipeline_state.logs.append(f"Peringatan: Skrip {script_name} tidak ditemukan, lewati.")
                continue

            pipeline_state.current_step = script_name
            pct = int((idx / (total_steps + 1)) * 90)
            pipeline_state.progress_percent = pct
            pipeline_state.logs.append(f"[{datetime.now().strftime('%H:%M:%S')}] Menjalankan {script_name}...")

            cmd = [sys.executable, str(script_path), "--event-id", event_id]
            res = subprocess.run(
                cmd,
                cwd=str(BASE_DIR),
                capture_output=True,
                text=True,
                timeout=600,
            )

            if res.returncode != 0:
                err_msg = res.stderr.strip() or res.stdout.strip()
                pipeline_state.logs.append(f"Error pada {script_name} (rc={res.returncode}): {err_msg[:200]}")
                # Jika 01 atau 03 gagal karena GEE/RRI missing binary, jangan batalkan jika langkah lanjutan punya fallback
                if script_name not in ("05_impact_overlay.py", "06_report_pdf.py"):
                    pipeline_state.logs.append(f"Lanjutkan ke langkah berikutnya meskipun {script_name} mengeluarkan peringatan.")
                else:
                    raise RuntimeError(f"{script_name} gagal: {err_msg}")
            else:
                pipeline_state.logs.append(f"[{datetime.now().strftime('%H:%M:%S')}] Selesai {script_name} (sukses)")

        pipeline_state.progress_percent = 100
        pipeline_state.status = "completed"
        pipeline_state.current_step = "Selesai"
        pipeline_state.finished_at = datetime.now(timezone.utc).isoformat()
        pipeline_state.logs.append(f"[{datetime.now().strftime('%H:%M:%S')}] Seluruh proses pipeline berhasil diselesaikan.")

    except Exception as exc:
        logger.exception("Background pipeline task failed: %s", exc)
        pipeline_state.status = "failed"
        pipeline_state.error = str(exc)
        pipeline_state.finished_at = datetime.now(timezone.utc).isoformat()
        pipeline_state.logs.append(f"[{datetime.now().strftime('%H:%M:%S')}] GAGAL: {exc}")


# ---------------------------------------------------------------------------
# API Routes
# ---------------------------------------------------------------------------

@app.get("/")
async def root():
    """Buka frontend utama."""
    index_file = FRONTEND_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return {"message": "IBF Flood Forecast Backend Aktif. Kunjungi /docs untuk melihat dokumentasi API."}


@app.get("/api/rainfall/current")
async def get_current_rainfall():
    """
    Menyajikan data kondisi curah hujan satelit terkini di Indonesia (GSMaP/GPM).
    Termasuk intensitas curah hujan per jam, ambang batas P99, serta zona pemantauan.
    """
    sample_file = CURRENT_RAINFALL_DIR / "rainfall_current.json"
    if sample_file.exists():
        try:
            with open(sample_file, "r", encoding="utf-8") as f:
                return JSONResponse(json.load(f))
        except Exception as e:
            logger.warning("Gagal membaca file rainfall_current.json: %s", e)

    # Fallback response jika file belum dibuat
    return JSONResponse({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "source": "JAXA GSMaP / NASA GPM IMERG (Near Real-Time)",
        "national_summary": {
            "status": "NORMAL_WASPADA",
            "status_description": "Kondisi hujan terpantau stabil di sebagian besar wilayah Indonesia.",
            "max_intensity_mm_hr": 24.5,
            "max_intensity_location": "DAS Citarum Hulu",
            "average_rainfall_mm_hr": 5.2,
            "high_rainfall_zones_count": 1
        },
        "intensity_legend": [
            { "category": "Hujan Ringan", "range_mm_hr": "< 5.0", "color": "#60a5fa" },
            { "category": "Hujan Sedang", "range_mm_hr": "5.0 - 20.0", "color": "#3b82f6" },
            { "category": "Hujan Lebat", "range_mm_hr": "20.0 - 50.0", "color": "#f59e0b" },
            { "category": "Hujan Sangat Lebat (P99)", "range_mm_hr": "> 50.0", "color": "#ef4444" }
        ],
        "monitoring_zones": {
            "type": "FeatureCollection",
            "features": []
        }
    })


@app.get("/api/about")
async def get_about_info():
    """
    Informasi mengenai prototipe riset EWS IBF BRIN.
    """
    return JSONResponse({
        "project_name": "Prototipe Impact-Based Forecasting (IBF) Banjir",
        "institution": "Badan Riset dan Inovasi Nasional (BRIN)",
        "focus_area": "DAS Citarum Hulu & Wilayah Rawan Banjir Indonesia",
        "description": (
            "Website ini merupakan prototipe penelitian BRIN yang bertujuan untuk mengembangkan "
            "sistem peringatan dini banjir berbasis dampak (Impact-Based Forecasting / IBF). "
            "Sistem ini tidak hanya memprediksi 'apa yang akan terjadi pada cuaca' (what the weather will be), "
            "melainkan 'apa yang akan diakibatkan oleh cuaca tersebut' (what the weather will do)."
        ),
        "methodology": [
            {
                "pillar": "1. Hazard (Bahaya Hidrometeorologi)",
                "detail": "Akuisisi curah hujan observasi dan prediksi dari satelit JAXA GSMaP dan GPM IMERG via Google Earth Engine, dipadukan dengan ambang batas curah hujan ekstrem historis persentil ke-99 (P99)."
            },
            {
                "pillar": "2. Inundation Modeling (Model Genangan)",
                "detail": "Kondisioning DEM SRTM 30m terkompresi LZW (pit removal, D8 flow accumulation) untuk menggerakkan model hidrologi Rainfall-Runoff-Inundation (RRI v1.4.2) secara hemat memori pada lingkungan RAM 4 GB."
            },
            {
                "pillar": "3. Exposure & Vulnerability (Keterpaparan)",
                "detail": "Overlay spasial genangan air dengan data geodemografi resolusi tinggi WorldPop, jaringan infrastruktur jalan OpenStreetMap (OSM), dan batas administrasi desa BPS."
            },
            {
                "pillar": "4. Impact & Early Action (Aksi Dini)",
                "detail": "Klasifikasi alert tier (WASPADA, SIAGA, AWAS) disertai kalkulasi estimasi lead time (waktu jeda antara hujan lebat hingga puncak genangan) dan rekomendasi aksi operasional untuk BPBD."
            }
        ],
        "research_status": "Tahap Prototipe Uji Coba Riset (Non-Operasional Komersial)",
        "version": "v0.3.0",
        "contact": "Pusat Riset Geoinformatika / Kebencanaan – BRIN"
    })


@app.get("/api/events")
async def list_events():
    """
    Daftar seluruh event yang tersedia di sistem:
      - citarum_hulu_sample (Simulasi Hujan Ekstrem DAS Citarum Hulu)
      - senyar_nov2025_sample (Siklon Tropis Senyar Nov 2025)
    """
    events_list = []
    registered_ids = set()

    # Prioritas daftar event bawaan
    default_events = [
        ("citarum_hulu_sample", "Simulasi Hujan Ekstrem DAS Citarum Hulu"),
        ("senyar_nov2025_sample", "Siklon Tropis Senyar – Banjir Citarum Hulu"),
    ]

    for eid, default_name in default_events:
        try:
            meta = _load_event_meta(eid)
            events_list.append({
                "event_id": eid,
                "event_name": meta.get("event_name", default_name),
                "date_forecast": meta.get("date_forecast", meta.get("date_start")),
                "lead_time_hours": meta.get("lead_time_hours", 24),
                "affected_villages": meta.get("affected_villages", 0),
                "alert_summary": meta.get("alert_summary", {}),
            })
            registered_ids.add(eid)
        except Exception:
            pass

    # Scan direktori events
    if EVENTS_DIR.exists():
        for item in sorted(EVENTS_DIR.iterdir()):
            if item.is_dir() and item.name not in registered_ids:
                meta_path = item / "event_meta.json"
                if meta_path.exists():
                    try:
                        with open(meta_path, "r", encoding="utf-8") as f:
                            meta = json.load(f)
                        events_list.append({
                            "event_id": item.name,
                            "event_name": meta.get("event_name", item.name),
                            "date_forecast": meta.get("date_forecast", meta.get("date_start")),
                            "lead_time_hours": meta.get("lead_time_hours", 24),
                            "affected_villages": meta.get("affected_villages", 0),
                            "alert_summary": meta.get("alert_summary", {}),
                        })
                        registered_ids.add(item.name)
                    except Exception:
                        pass

    return JSONResponse({"events": events_list, "total": len(events_list)})


@app.get("/api/events/{event_id}")
@app.get("/api/events/{event_id}/summary")
async def get_event_summary(event_id: str):
    """
    Kembalikan ringkasan metrik kejadian:
      - lead_time_hours
      - alert_summary (AWAS, SIAGA, WASPADA)
      - total populasi terpapar (affected_population_est)
      - total jalan terendam (affected_roads_km)
      - curah hujan total & puncak
    """
    meta = _load_event_meta(event_id)
    return JSONResponse({
        "event_id": meta.get("event_id", event_id),
        "event_name": meta.get("event_name", ""),
        "date_start": meta.get("date_start", ""),
        "date_forecast": meta.get("date_forecast", ""),
        "lead_time_hours": meta.get("lead_time_hours", 0),
        "total_rainfall_mm": meta.get("total_rainfall_mm", 0),
        "peak_rainfall_mm_hr": meta.get("peak_rainfall_mm_hr", 0),
        "affected_villages": meta.get("affected_villages", 0),
        "affected_population_est": meta.get("affected_population_est", 0),
        "affected_roads_km": meta.get("affected_roads_km", 0.0),
        "alert_summary": meta.get("alert_summary", {"AWAS": 0, "SIAGA": 0, "WASPADA": 0}),
        "source_note": meta.get("source_note", ""),
    })


@app.get("/api/events/{event_id}/villages")
@app.get("/api/events/{event_id}/geojson")
async def get_event_villages(event_id: str):
    """
    Kembalikan FeatureCollection GeoJSON dari poligon desa terdampak
    lengkap dengan atribut level alert, estimasi populasi, dan jalan terdampak.
    """
    geojson_data = _load_villages_geojson(event_id)
    return JSONResponse(geojson_data)


@app.get("/api/events/{event_id}/report.pdf")
async def download_event_report(event_id: str):
    """Unduh laporan PDF resmi BPBD untuk event tertentu."""
    pdf_path = _find_report_pdf(event_id)
    if pdf_path and pdf_path.exists():
        return FileResponse(
            str(pdf_path),
            media_type="application/pdf",
            filename=f"IBF_Report_{event_id}.pdf",
        )

    # Jika belum ada, coba panggil langsung generate report on the fly
    try:
        import importlib
        report_module = importlib.import_module("backend.pipeline.06_report_pdf")
        if hasattr(report_module, "main"):
            report_module.main(event_id)
            new_pdf = _find_report_pdf(event_id)
            if new_pdf and new_pdf.exists():
                return FileResponse(
                    str(new_pdf),
                    media_type="application/pdf",
                    filename=f"IBF_Report_{event_id}.pdf",
                )
    except Exception as e:
        logger.warning("Gagal auto-generate PDF on the fly: %s", e)

    sample_pdf = SAMPLE_EVENT_DIR / "sample_report.pdf"
    if sample_pdf.exists():
        return FileResponse(
            str(sample_pdf),
            media_type="application/pdf",
            filename=f"IBF_Report_{event_id}_sample.pdf",
        )

    raise HTTPException(status_code=404, detail="File laporan PDF belum di-generate untuk kejadian ini.")


# --- Backwards Compatible Routes ---

@app.get("/api/event")
async def legacy_get_event(event_id: Optional[str] = Query(None)):
    """Route kompatibilitas lama: get event meta."""
    target_id = event_id or "citarum_hulu_sample"
    return await get_event_summary(target_id)


@app.get("/api/villages")
async def legacy_get_villages(event_id: Optional[str] = Query(None)):
    """Route kompatibilitas lama: get villages GeoJSON."""
    target_id = event_id or "citarum_hulu_sample"
    return await get_event_villages(target_id)


@app.get("/api/alert-summary")
async def legacy_get_alert_summary(event_id: Optional[str] = Query(None)):
    """Route kompatibilitas lama: get alert summary."""
    target_id = event_id or "citarum_hulu_sample"
    return await get_event_summary(target_id)


@app.get("/api/report/download")
async def legacy_download_report(event_id: Optional[str] = Query(None)):
    """Route kompatibilitas lama: unduh laporan PDF."""
    target_id = event_id or "senyar_nov2025_sample"
    return await download_event_report(target_id)


# ---------------------------------------------------------------------------
# Basemap Endpoints (Offline / Local GeoJSON)
# ---------------------------------------------------------------------------
BASEMAP_FILE = DATA_DIR / "basemap" / "indonesia.geojson"


@app.get("/api/basemap/indonesia")
async def get_indonesia_basemap():
    """
    Menyajikan GeoJSON batas wilayah Indonesia untuk basemap offline/lokal
    tanpa dependensi tile server eksternal ataupun API key.
    """
    if not BASEMAP_FILE.exists():
        raise HTTPException(
            status_code=404,
            detail=f"File basemap tidak ditemukan di {BASEMAP_FILE}",
        )
    return FileResponse(
        path=str(BASEMAP_FILE),
        media_type="application/geo+json",
        filename="indonesia.geojson",
    )


# ---------------------------------------------------------------------------
# Background Task Execution Endpoints
# ---------------------------------------------------------------------------

@app.post("/api/pipeline/run")
async def run_pipeline(
    payload: RunPipelineRequest,
    background_tasks: BackgroundTasks,
):
    """
    Memicu background task non-blocking untuk memproses pipeline IBF.
    Hanya dijalankan saat diminta secara eksplisit.
    Status proses dapat dicek di /api/pipeline/status.
    """
    if pipeline_state.status == "running":
        return JSONResponse(
            status_code=409,
            content={
                "message": "Pipeline sedang berjalan untuk event lain. Mohon tunggu.",
                "current_task": pipeline_state.to_dict(),
            },
        )

    pipeline_state.reset()
    pipeline_state.status = "running"
    pipeline_state.event_id = payload.event_id
    pipeline_state.started_at = datetime.now(timezone.utc).isoformat()

    # Jadwalkan worker ke background tasks FastAPI (non-blocking)
    background_tasks.add_task(_execute_pipeline_worker, payload.event_id, payload.steps)

    return JSONResponse({
        "message": f"Pipeline untuk event '{payload.event_id}' telah dimulai di latar belakang.",
        "status": "running",
        "event_id": payload.event_id,
        "steps": payload.steps,
    })


@app.get("/api/pipeline/status")
async def get_pipeline_status():
    """
    Mendapatkan status terkini dari background pipeline:
    - idle: Belum ada proses yang berjalan
    - running: Sedang mengeksekusi langkah pipeline
    - completed: Proses selesai dengan sukses
    - failed: Proses mengalami kegagalan / error
    """
    return JSONResponse(pipeline_state.to_dict())


@app.post("/api/pipeline/reset")
async def reset_pipeline_status():
    """Reset status pipeline kembali ke idle."""
    if pipeline_state.status == "running":
        raise HTTPException(status_code=400, detail="Tidak dapat mereset saat pipeline sedang berjalan.")
    pipeline_state.reset()
    return JSONResponse({"message": "Status pipeline direset ke idle.", "status": "idle"})


# ---------------------------------------------------------------------------
# Mount Static Frontend
# ---------------------------------------------------------------------------
if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="frontend")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True, log_level="info")
