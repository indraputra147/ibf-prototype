# 🌊 IBF Flood Prototype – Indonesia

> **Impact-Based Forecasting** untuk banjir di DAS Citarum Hulu,
> studi kasus Siklon Tropis Senyar November 2025.

## Fitur

- 🗺️ **Peta interaktif** (Leaflet.js) – visualisasi desa terdampak dengan warna alert tier
- 🚨 **Alert Tier** – WASPADA / SIAGA / AWAS berdasarkan kedalaman genangan
- ⏱️ **Lead Time** – estimasi waktu sebelum banjir tiba per desa
- 📊 **Rekap Dampak** – tabel desa terdampak, populasi terpapar, aksi yang direkomendasikan
- 📄 **Download PDF** – laporan ringkasan kejadian (placeholder/auto-generated)

## Struktur Proyek

```
ibf-prototype/
├── config/
│   └── settings.yaml          # Konfigurasi utama
├── backend/
│   ├── api/
│   │   └── main.py            # FastAPI backend
│   └── pipeline/
│       ├── 01_acquire_gee.py  # Akuisisi data GEE
│       ├── 02_preprocess.py   # Preprocessing raster
│       ├── 03_flood_model.py  # Model banjir sederhana
│       ├── 04_impact_assess.py# Penilaian dampak
│       ├── 05_trigger_alert.py# Trigger & diseminasi
│       └── 06_report_pdf.py   # Generate laporan PDF
├── frontend/
│   ├── index.html             # Halaman utama
│   ├── app.js                 # Leaflet.js logic
│   └── styles.css             # Dark-theme stylesheet
├── data/
│   └── sample_event/
│       ├── event_meta.json    # Metadata kejadian sampel
│       └── villages_impact.geojson  # GeoJSON desa terdampak
├── requirements.txt
├── run.sh
└── README.md
```

## Quick Start

```bash
# 1. Buat virtual environment (opsional tapi direkomendasikan)
python3 -m venv .venv && source .venv/bin/activate

# 2. Install dependensi (ringan, ~15 MB)
pip install -r requirements.txt

# 3. Jalankan
bash run.sh
```

Buka browser → **http://localhost:8000**

## Catatan RAM 4 GB

- Backend menggunakan **uvicorn** single-worker (default) → hemat memori
- Frontend murni **vanilla JS + Leaflet CDN** → tanpa build step / node_modules
- Pipeline scripts adalah **placeholder** – jalankan satu per satu sesuai kebutuhan
- Untuk PDF report: `pip install fpdf2` lalu `python backend/pipeline/06_report_pdf.py`

## Roadmap

- [ ] Integrasi GEE API (step 01)
- [ ] Model banjir SCS-CN + raster routing (step 03)
- [ ] Zonal statistics dengan geopandas/rasterstats (step 04)
- [ ] Notifikasi real-time (Telegram/WA webhook)
- [ ] Dashboard multi-event / historis
- [ ] Deploy ke cloud (GCP Cloud Run / Railway)

## Lisensi

Internal prototype – belum dirilis publik.
