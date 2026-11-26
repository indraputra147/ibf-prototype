# 📘 Panduan Eksekusi & Verifikasi di Laptop 4 GB RAM
**Impact-Based Forecasting (IBF) Banjir – DAS Citarum Hulu**

Panduan ini disusun secara spesifik untuk menjalankan seluruh pipeline geospasial hidrometeorologi (GEE, GDAL, WhiteboxTools, Model RRI, SAR validation, Impact overlay) dan aplikasi dasbor web (FastAPI + Leaflet.js) pada lingkungan komputasi terbatas (**RAM 4 GB**).

---

## 📑 Daftar Isi
1. [Manajemen Memori & Konfigurasi Swap (Kritis)](#1-manajemen-memori--konfigurasi-swap-kritis)
2. [Instalasi Dependensi & Lingkungan Virtual](#2-instalasi-dependensi--lingkungan-virtual)
3. [Urutan Eksekusi Pipeline Geospasial (Langkah 01 – 06)](#3-urutan-eksekusi-pipeline-geospasial-langkah-01--06)
4. [Menjalankan Backend FastAPI & Local Web Leaflet.js](#4-menjalankan-backend-fastapi--local-web-leafletjs)
5. [Checklist Verifikasi Cepat (Quick Test Suite)](#5-checklist-verifikasi-cepat-quick-test-suite)
6. [Penyelesaian Masalah (Troubleshooting)](#6-penyelesaian-masalah-troubleshooting)

---

## 1. Manajemen Memori & Konfigurasi Swap (Kritis)

Pada laptop dengan RAM fisik 4 GB, sistem operasi dan browser modern menyita sekitar 1.5 – 2 GB RAM. Proses pengolahan raster resolusi 30 m dan eksekusi model numerik RRI dapat melampaui sisa RAM yang ada. **Tanpa swap yang memadai, Linux Kernel akan mematikan proses melalui OOM-Killer (*Out-of-Memory Killer*)**.

### A. Periksa Status RAM dan Swap Saat Ini
Jalankan di terminal:
```bash
free -h
swapon --show
```
*Pastikan kapasitas `Swap` tersedia minimal **6 GB – 8 GB**.*

### B. Membuat atau Menambah Swap File 8 GB (Linux)
Jika swap belum ada atau berukuran < 4 GB, buat swap file 8 GB:

```bash
# 1. Nonaktifkan swap sementara jika ingin membuat ulang
sudo swapoff -a

# 2. Alokasikan file swap 8 GB
sudo fallocate -l 8G /swapfile || sudo dd if=/dev/zero of=/swapfile bs=1M count=8192

# 3. Kunci hak akses file (hanya root)
sudo chmod 600 /swapfile

# 4. Format sebagai area swap
sudo mkswap /swapfile

# 5. Aktifkan swap
sudo swapon /swapfile

# 6. Jadikan permanen saat reboot (jika belum ada di fstab)
grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

### C. Optimasi Perilaku Kernel Linux untuk Pengolahan Raster
Atur parameter *swappiness* dan *cache pressure* agar OS agresif memindahkan memori pasif ke swap:
```bash
sudo sysctl vm.swappiness=60
sudo sysctl vm.vfs_cache_pressure=50
```

### D. Bersihkan Cache Memori Sebelum Menjalankan Komputasi Berat
Sebelum memulai langkah `02_dem_preprocess` atau `03_rri_runner`, bersihkan file-cache Linux:
```bash
sync && sudo sysctl -w vm.drop_caches=3
```

---

## 2. Instalasi Dependensi & Lingkungan Virtual

Gunakan Python virtual environment untuk mengisolasi pustaka:

```bash
cd /home/aray/Website/hidrometeo-web/ibf-prototype

# 1. Buat dan aktifkan venv
python3 -m venv .venv
source .venv/bin/activate

# 2. Upgrade pip
pip install --upgrade pip

# 3. Instal pustaka utama
pip install fastapi uvicorn[standard] pyyaml earthengine-api \
            rasterio geopandas shapely fiona rasterstats \
            reportlab matplotlib whitebox pyogrio
```

---

## 3. Urutan Eksekusi Pipeline Geospasial (Langkah 01 – 06)

Setiap skrip pipeline dirancang dapat dipanggil langsung dari CLI dengan parameter `--event-id`. Memori dibersihkan secara agresif di setiap akhir langkah menggunakan `gc.collect()`.

Default Event ID yang digunakan: `SIKLON-SENYAR-2025-11`

```
Data Remote Sensing (GEE)
          │
          ▼
   [01_acquire_gee.py]   ──► Grid Curah Hujan GSMaP (GeoTIFF) + Threshold P99
          │
   [02_dem_preprocess.py] ──► Reproject UTM 48S, Pit Removal, D8, River Net (Format RRI)
          │
   [03_rri_runner.py]    ──► Simulasi Banjir RRI (Isolated CWD, chunked I/O)
          │
   [04_sar_validate.py]  ──► Validasi Satelit SAR Sentinel-1 (POD, FAR, CSI, F1)
          │
   [05_impact_overlay.py] ──► Overlay Populasi, Jalan, Desa & Lead Time
          │
   [06_report_pdf.py]    ──► Kompilasi Dokumen Laporan PDF Resmi BPBD
```

---

### Langkah 01 — Akuisisi Curah Hujan GEE (GSMaP)
Menghubungkan ke Earth Engine, mengambil series `hourlyPrecipRateGC`, klip ke batas DAS Citarum, menghitung ambang P99 historis, dan mengekspor GeoTIFF:
```bash
# Menggunakan Application Default Credentials atau akun interaktif
python backend/pipeline/01_acquire_gee.py --event-id SIKLON-SENYAR-2025-11

# Jika menggunakan Service Account:
# EE_SERVICE_ACCOUNT=sa@project.iam.gserviceaccount.com EE_KEY_FILE=key.json \
# python backend/pipeline/01_acquire_gee.py --event-id SIKLON-SENYAR-2025-11
```
*Output: `output/rainfall/SIKLON-SENYAR-2025-11/*.tif` dan ringkasan P99 JSON.*

---

### Langkah 02 — Pre-processing DEM Hemat Memori
Klip DEM SRTM 30 m Jawa Barat ke batas DAS Citarum, reprojeksi ke `EPSG:32748` (UTM 48S) dengan kompresi LZW tiled, *pit remove* (WhiteboxTools single-thread), kalkulasi D8 flow direction, flow accumulation, dan konversi ke biner RRI (`dem.bin`, `dir.bin`, `acc.bin`, `rivnum.bin`):
```bash
python backend/pipeline/02_dem_preprocess.py --event-id SIKLON-SENYAR-2025-11
```
*Fitur RAM 4 GB:* Batasan cache GDAL `-wm 3072`, Whitebox single thread `wbt.set_max_procs(1)`, serta pembacaan blok biner per 256 piksel.  
*Output: `output/dem_preprocess/` dan `output/rri_input/SIKLON-SENYAR-2025-11/`.*

---

### Langkah 03 — Eksekusi Model Hidrologi RRI
Konversi GeoTIFF hujan ke ASCII RRI secara *chunked*, buat konfigurasi namelist (`dt=60s`, `n_channel=0.03`, `n_floodplain=0.10`), dan jalankan binary RRI di folder terisolasi:
```bash
python backend/pipeline/03_rri_runner.py --event-id SIKLON-SENYAR-2025-11
```
*Fitur RAM 4 GB:* Batasan OpenMP `OMP_NUM_THREADS=2`, timeout pelindung 3600 detik, streaming log ke file disk `rri_run.log`.  
*Output: `output/rri_run/SIKLON-SENYAR-2025-11/` dan `output/flood_depth/SIKLON-SENYAR-2025-11/max_depth_*.tif`.*

---

### Langkah 04 — Validasi Genangan vs Citra SAR Sentinel-1
Menghitung kontingensi (`Hits`, `Misses`, `False Alarms`, `Correct Negatives`) dan metrik hidrologi (`POD`, `FAR`, `CSI`, `F1`, `Bias`) secara *block-wise*:
```bash
# Jika memiliki data referensi SAR Sentinel-1 GRD:
python backend/pipeline/04_sar_validate.py --event-id SIKLON-SENYAR-2025-11 --sar-path data/sample_event/sentinel1_grd.tif

# Atau jika dijalankan tanpa data SAR (dry run verifikasi):
python backend/pipeline/04_sar_validate.py --event-id SIKLON-SENYAR-2025-11
```
*Output: `output/validation/SIKLON-SENYAR-2025-11/validation_summary_*.json` dan peta kategori validasi.*

---

### Langkah 05 — Overlay Dampak (Populasi, Jalan, Desa) & Lead Time
Menghitung kedalaman maksimum dan rata-rata per desa, memotong data jaringan jalan (OSM) dan populasi (WorldPop), menghitung *lead time* dari saat hujan melampaui P99 hingga banjir tiba, serta mengklasifikasikan alert tier (`AWAS`, `SIAGA`, `WASPADA`):
```bash
python backend/pipeline/05_impact_overlay.py --event-id SIKLON-SENYAR-2025-11
```
*Output: `output/impact/SIKLON-SENYAR-2025-11/villages_impact_*.geojson` dan ringkasan dampak.*

---

### Langkah 06 — Pembuatan Laporan Resmi BPBD (PDF)
Membuat visualisasi peta spasial kedalaman genangan (`matplotlib`) dan menyusun dokumen PDF multi-halaman (`reportlab`) berisi tabel desa, rekapitulasi dampak, dan SOP evakuasi:
```bash
python backend/pipeline/06_report_pdf.py --event-id SIKLON-SENYAR-2025-11
```
*Output: `output/reports/SIKLON-SENYAR-2025-11/IBF_Report_SIKLON-SENYAR-2025-11.pdf`.*

---

## 4. Menjalankan Backend FastAPI & Local Web Leaflet.js

Setelah pipeline atau data sampel tersedia, jalankan server lokal:

```bash
# Opsi 1: Melalui skrip runner
bash run.sh

# Opsi 2: Perintah langsung uvicorn
python -m uvicorn backend.api.main:app --host 0.0.0.0 --port 8000 --reload
```

Buka peramban web pada laptop:
* **Dasbor Peta Interaktif**: [http://localhost:8000](http://localhost:8000)
* **Dokumentasi API Swagger**: [http://localhost:8000/docs](http://localhost:8000/docs)
* **Status Background Task**: [http://localhost:8000/api/pipeline/status](http://localhost:8000/api/pipeline/status)

### Fitur Pada Tampilan Web:
1. **Pilihan Event**: Dropdown untuk berganti instan antara `Simulasi Hujan Ekstrem DAS Citarum Hulu` dan `Siklon Tropis Senyar Nov 2025`.
2. **Peta Leaflet**: Layer poligon desa dengan kode warna tier bahaya, tooltip interaktif, dan kontrol basemap.
3. **Status Bar Pipeline**: Indikator status `idle` / `running` / `completed` / `failed` dengan tombol untuk memicu kalkulasi ulang pipeline secara *non-blocking*.
4. **Tabel Interaktif**: Klik baris desa manapun untuk langsung mengarahkan peta ke desa tersebut.
5. **Tombol Unduh PDF**: Mengunduh langsung dokumen resmi peringatan dini BPBD.

---

## 5. Checklist Verifikasi Cepat (Quick Test Suite)

Gunakan checklist ini untuk menguji seluruh sistem hanya dalam **15 detik** tanpa perlu menunggu pengunduhan satelit atau simulasi panjang:

- [ ] **1. Verifikasi Swap Memori**:
  ```bash
  free -h | grep -i swap
  ```
  *Ekspektasi: Kolom `total` menunjukkan minimal 4.0Gi (disarankan 8.0Gi).*

- [ ] **2. Uji Kompilasi Seluruh Kode Pipeline & API**:
  ```bash
  python3 -m py_compile backend/pipeline/*.py backend/api/main.py
  ```
  *Ekspektasi: Tidak ada syntax error atau exception.*

- [ ] **3. Eksekusi Uji End-to-End API via TestClient**:
  ```bash
  python3 -c "
  from fastapi.testclient import TestClient
  from backend.api.main import app
  c = TestClient(app)
  assert c.get('/').status_code == 200
  assert c.get('/api/events').status_code == 200
  assert len(c.get('/api/events').json()['events']) >= 2
  assert c.get('/api/events/citarum_hulu_sample/villages').status_code == 200
  assert c.get('/api/events/senyar_nov2025_sample/report.pdf').status_code == 200
  assert c.get('/api/pipeline/status').json()['status'] in ('idle', 'completed', 'running')
  print('Semua endpoint API terverifikasi sukses!')
  "
  ```
  *Ekspektasi: Pesan `Semua endpoint API terverifikasi sukses!` muncul.*

- [ ] **4. Uji Cepat Pipeline Step 05 & 06 Menggunakan Data Sampel**:
  ```bash
  python backend/pipeline/05_impact_overlay.py --event-id SIKLON-SENYAR-2025-11
  python backend/pipeline/06_report_pdf.py --event-id SIKLON-SENYAR-2025-11
  ```
  *Ekspektasi: File `output/reports/SIKLON-SENYAR-2025-11/IBF_Report_SIKLON-SENYAR-2025-11.pdf` berhasil diperbarui.*

---

## 6. Penyelesaian Masalah (Troubleshooting)

| Gejala Masalah | Penyebab Utama | Solusi |
|---|---|---|
| `Killed` saat menjalankan `02_dem_preprocess.py` | Linux OOM-Killer mematikan proses karena kehabisan RAM fisik. | Aktifkan swap 8 GB (lihat [Bagian 1](#1-manajemen-memori--konfigurasi-swap-kritis)) dan jalankan `sync && sudo sysctl -w vm.drop_caches=3` sebelum menjalankan skrip. |
| `ee.EEException: Not authenticated` pada langkah 01 | Earth Engine belum diotentikasi di laptop lokal. | Jalankan `python3 -c "import ee; ee.Authenticate()"` satu kali di browser, atau gunakan file sampel yang telah disediakan. |
| Binary RRI `Permission denied` pada langkah 03 | Izin eksekusi Linux (`+x`) belum diset pada binary. | Jalankan `chmod +x RRI-CUI/source/rri_1_4_2_7_ifx`. Skrip `03_rri_runner.py` juga secara otomatis menambahkan izin ini. |
| Map Leaflet abu-abu / tile tidak muncul | Masalah koneksi internet untuk memuat tile OpenStreetMap. | Periksa koneksi internet laptop; Leaflet dan tile OSM membutuhkan akses web publik. |
| Port 8000 sudah terpakai (`Address already in use`) | Proses uvicorn lama masih berjalan di latar belakang. | Hentikan proses lama dengan `fuser -k 8000/tcp` atau ganti port: `uvicorn backend.api.main:app --port 8080`. |
