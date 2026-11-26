#!/usr/bin/env python3
"""
Pipeline Step 06 – Generate PDF Report untuk BPBD
====================================================
Laporan PDF ringkas menggunakan reportlab & matplotlib berisi:
  • Judul & ringkasan kejadian
  • Peta genangan (matplotlib/cartopy)
  • Tabel rekap desa terdampak
  • Alert tier (WASPADA / SIAGA / AWAS) dengan warna
  • Rekomendasi tindakan per tier

CLI: python 06_report_pdf.py --event-id SIKLON-SENYAR-2025-11

Dependensi: reportlab, matplotlib, numpy, pyyaml
"""

from __future__ import annotations

import argparse
import gc
import io
import json
import logging
import sys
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

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s – %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("06_report_pdf")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
WIB = timezone(timedelta(hours=7))
PAGE_WIDTH = 595.27     # A4 points
PAGE_HEIGHT = 841.89

# Alert tier colors (RGB 0-1 for reportlab)
TIER_COLORS = {
    "AWAS":    (0.957, 0.263, 0.212),   # #F44336
    "SIAGA":   (1.000, 0.596, 0.000),   # #FF9800
    "WASPADA": (1.000, 0.757, 0.027),   # #FFC107
    "AMAN":    (0.298, 0.686, 0.314),   # #4CAF50
}

TIER_ACTIONS = {
    "AWAS":    "Evakuasi segera ke titik kumpul; aktifkan posko darurat",
    "SIAGA":   "Siapkan barang penting; siaga evakuasi; koordinasi SAR",
    "WASPADA": "Pantau info cuaca & tinggi muka air; siapkan jalur evakuasi",
    "AMAN":    "Tidak ada tindakan khusus – lanjutkan monitoring",
}


# ═══════════════════════════════════════════════════════════════════════════
# Helper
# ═══════════════════════════════════════════════════════════════════════════
def load_config() -> dict:
    with open(CONFIG_PATH, "r") as f:
        return yaml.safe_load(f)


def load_event_meta(event_id: str) -> dict:
    # Cari di impact dir dulu, lalu sample_event
    for base in [
        OUTPUT_DIR / "impact" / event_id,
        DATA_DIR / "sample_event",
    ]:
        path = base / "event_meta.json"
        if path.exists():
            with open(path, "r") as f:
                return json.load(f)
    raise FileNotFoundError(f"event_meta.json tidak ditemukan untuk {event_id}")


def load_villages_geojson(event_id: str) -> dict:
    for base in [
        OUTPUT_DIR / "impact" / event_id,
        DATA_DIR / "sample_event",
    ]:
        for name in [f"villages_impact_{event_id}.geojson", "villages_impact.geojson"]:
            path = base / name
            if path.exists():
                with open(path, "r") as f:
                    return json.load(f)
    raise FileNotFoundError(f"villages_impact.geojson tidak ditemukan untuk {event_id}")


# ═══════════════════════════════════════════════════════════════════════════
# Map generation (matplotlib)
# ═══════════════════════════════════════════════════════════════════════════
def generate_flood_map(
    geojson_data: dict,
    flood_depth_path: Optional[Path] = None,
    output_path: Optional[Path] = None,
    config: Optional[dict] = None,
) -> bytes:
    """
    Buat peta genangan dengan matplotlib.
    Returns PNG bytes (bisa juga simpan ke file).
    """
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.patches as mpatches
    from matplotlib.colors import LinearSegmentedColormap
    from matplotlib.collections import PatchCollection

    fig, ax = plt.subplots(1, 1, figsize=(8, 7), dpi=150)

    # Batas peta dari config
    if config:
        bbox = config.get("area_of_interest", {}).get("bbox", [107.45, -7.15, 107.85, -6.75])
    else:
        bbox = [107.45, -7.15, 107.85, -6.75]

    ax.set_xlim(bbox[0] - 0.02, bbox[2] + 0.02)
    ax.set_ylim(bbox[1] - 0.02, bbox[3] + 0.02)

    # Plot flood depth raster jika ada
    if flood_depth_path and flood_depth_path.exists():
        try:
            import rasterio
            with rasterio.open(flood_depth_path) as src:
                data = src.read(1)
                extent = [src.bounds.left, src.bounds.right,
                          src.bounds.bottom, src.bounds.top]
                # Mask nodata
                masked = np.ma.masked_where(
                    (data <= 0) | (data == -9999) | np.isnan(data), data
                )
                # Custom colormap: biru muda → biru tua
                flood_cmap = LinearSegmentedColormap.from_list(
                    "flood", ["#BBDEFB", "#1565C0", "#0D47A1"], N=256
                )
                im = ax.imshow(
                    masked, extent=extent, origin="upper",
                    cmap=flood_cmap, vmin=0.05, vmax=2.0, alpha=0.7,
                )
                cbar = plt.colorbar(im, ax=ax, shrink=0.6, pad=0.02)
                cbar.set_label("Kedalaman genangan (m)", fontsize=8)
        except Exception as e:
            logger.warning("Gagal plot depth raster: %s", e)

    # Plot village polygons dengan warna alert
    features = geojson_data.get("features", [])
    for feat in features:
        props = feat.get("properties", {})
        geom = feat.get("geometry", {})
        label = props.get("alert_label", "AMAN")
        color = TIER_COLORS.get(label, (0.5, 0.5, 0.5))

        if geom.get("type") == "Polygon":
            coords = geom["coordinates"][0]
            xs = [c[0] for c in coords]
            ys = [c[1] for c in coords]
            ax.fill(xs, ys, alpha=0.4, color=color, edgecolor="black", linewidth=0.5)
            # Label desa
            cx = np.mean(xs)
            cy = np.mean(ys)
            desa_name = props.get("nama_desa", "")
            ax.text(cx, cy, desa_name, fontsize=5, ha="center", va="center",
                    fontweight="bold", color="black",
                    bbox=dict(boxstyle="round,pad=0.1", facecolor="white", alpha=0.7, linewidth=0))

    # Legend
    legend_patches = [
        mpatches.Patch(color=TIER_COLORS["AWAS"], alpha=0.6, label="AWAS (≥1.0 m)"),
        mpatches.Patch(color=TIER_COLORS["SIAGA"], alpha=0.6, label="SIAGA (0.5–1.0 m)"),
        mpatches.Patch(color=TIER_COLORS["WASPADA"], alpha=0.6, label="WASPADA (0.1–0.5 m)"),
    ]
    ax.legend(handles=legend_patches, loc="lower left", fontsize=7,
              framealpha=0.9, title="Alert Tier", title_fontsize=8)

    ax.set_xlabel("Longitude", fontsize=8)
    ax.set_ylabel("Latitude", fontsize=8)
    ax.set_title("Peta Genangan & Alert Tier – DAS Citarum Hulu", fontsize=10, fontweight="bold")
    ax.tick_params(labelsize=7)
    ax.grid(True, alpha=0.3, linestyle="--")

    # Attribution
    ax.text(0.99, 0.01, "IBF Prototype v0.1 | Data: GSMaP/RRI",
            transform=ax.transAxes, fontsize=5, ha="right", va="bottom",
            color="gray", style="italic")

    plt.tight_layout()

    # Save to bytes
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, bbox_inches="tight")
    plt.close(fig)
    buf.seek(0)
    png_bytes = buf.read()

    # Also save to file
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(png_bytes)
        logger.info("  Peta disimpan: %s (%.1f KB)", output_path.name, len(png_bytes) / 1024)

    gc.collect()
    return png_bytes


# ═══════════════════════════════════════════════════════════════════════════
# PDF generation (reportlab)
# ═══════════════════════════════════════════════════════════════════════════
def generate_pdf_report(
    event_id: str,
    event_meta: dict,
    geojson_data: dict,
    map_png_bytes: bytes,
    output_path: Path,
    validation_summary: Optional[dict] = None,
) -> Path:
    """
    Buat laporan PDF lengkap untuk BPBD menggunakan reportlab.
    """
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm, cm
    from reportlab.lib.colors import HexColor, black, white, grey
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
    from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle,
        Image as RLImage, PageBreak, HRFlowable,
    )

    logger.info("Generate PDF report …")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    doc = SimpleDocTemplate(
        str(output_path),
        pagesize=A4,
        topMargin=1.5 * cm,
        bottomMargin=1.5 * cm,
        leftMargin=1.5 * cm,
        rightMargin=1.5 * cm,
        title=f"IBF Report – {event_id}",
        author="IBF Prototype v0.1",
    )

    styles = getSampleStyleSheet()

    # Custom styles
    styles.add(ParagraphStyle(
        "ReportTitle",
        parent=styles["Title"],
        fontSize=18,
        leading=22,
        textColor=HexColor("#1565C0"),
        spaceAfter=4 * mm,
    ))
    styles.add(ParagraphStyle(
        "ReportSubtitle",
        parent=styles["Normal"],
        fontSize=12,
        leading=14,
        textColor=HexColor("#424242"),
        alignment=TA_CENTER,
        spaceAfter=8 * mm,
    ))
    styles.add(ParagraphStyle(
        "SectionTitle",
        parent=styles["Heading2"],
        fontSize=13,
        textColor=HexColor("#1565C0"),
        spaceBefore=6 * mm,
        spaceAfter=3 * mm,
        borderWidth=0,
        borderPadding=0,
    ))
    styles.add(ParagraphStyle(
        "CellText",
        parent=styles["Normal"],
        fontSize=7,
        leading=9,
    ))

    story = []
    page_w = A4[0] - 3 * cm  # usable width

    # ── Header / Title ──
    story.append(Paragraph(
        "LAPORAN PERINGATAN DINI BANJIR",
        styles["ReportTitle"],
    ))
    story.append(Paragraph(
        "Impact-Based Forecasting – Prototipe",
        styles["ReportSubtitle"],
    ))

    event_name = event_meta.get("event_name", event_id)
    story.append(Paragraph(
        f"<b>{event_name}</b>",
        ParagraphStyle("EventName", parent=styles["Normal"], fontSize=11,
                       alignment=TA_CENTER, spaceAfter=4 * mm),
    ))

    now_wib = datetime.now(WIB).strftime("%d %B %Y, %H:%M WIB")
    story.append(Paragraph(
        f"Diterbitkan: {now_wib}",
        ParagraphStyle("Timestamp", parent=styles["Normal"], fontSize=8,
                       alignment=TA_CENTER, textColor=grey, spaceAfter=6 * mm),
    ))

    story.append(HRFlowable(width="100%", thickness=1, color=HexColor("#1565C0")))
    story.append(Spacer(1, 4 * mm))

    # ── Ringkasan Kejadian ──
    story.append(Paragraph("1. Ringkasan Kejadian", styles["SectionTitle"]))

    summary_data = [
        ["Parameter", "Nilai"],
        ["Event ID", event_meta.get("event_id", "-")],
        ["Tanggal Forecast", event_meta.get("date_forecast", "-")],
        ["Lead Time", f"{event_meta.get('lead_time_hours', '-')} jam"],
        ["Curah Hujan Total", f"{event_meta.get('total_rainfall_mm', '-')} mm"],
        ["Curah Hujan Puncak", f"{event_meta.get('peak_rainfall_mm_hr', '-')} mm/jam"],
        ["Desa Terdampak", str(event_meta.get("affected_villages", "-"))],
        ["Populasi Terpapar", f"{event_meta.get('affected_population_est', 0):,} jiwa"],
    ]

    summary_table = Table(summary_data, colWidths=[page_w * 0.4, page_w * 0.6])
    summary_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), HexColor("#1565C0")),
        ("TEXTCOLOR", (0, 0), (-1, 0), white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("ALIGN", (0, 0), (-1, -1), "LEFT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, grey),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [HexColor("#F5F5F5"), white]),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(summary_table)
    story.append(Spacer(1, 4 * mm))

    # ── Distribusi Alert ──
    story.append(Paragraph("2. Distribusi Alert Tier", styles["SectionTitle"]))

    alert = event_meta.get("alert_summary", {})
    alert_data = [
        ["Tier", "Level", "Jumlah Desa", "Rekomendasi Tindakan"],
    ]
    for tier_label, tier_color_hex, tier_num in [
        ("AWAS", "#F44336", 3),
        ("SIAGA", "#FF9800", 2),
        ("WASPADA", "#FFC107", 1),
    ]:
        count = alert.get(tier_label, 0)
        action = TIER_ACTIONS.get(tier_label, "-")
        alert_data.append([
            f"Tier {tier_num}",
            tier_label,
            str(count),
            Paragraph(action, styles["CellText"]),
        ])

    alert_table = Table(
        alert_data,
        colWidths=[page_w * 0.1, page_w * 0.12, page_w * 0.13, page_w * 0.65],
    )
    alert_style = [
        ("BACKGROUND", (0, 0), (-1, 0), HexColor("#1565C0")),
        ("TEXTCOLOR", (0, 0), (-1, 0), white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("ALIGN", (0, 0), (2, -1), "CENTER"),
        ("ALIGN", (3, 0), (3, -1), "LEFT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, grey),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]
    # Warna baris per tier
    for i, color_hex in enumerate(["#FFCDD2", "#FFE0B2", "#FFF9C4"], start=1):
        if i < len(alert_data):
            alert_style.append(("BACKGROUND", (0, i), (-1, i), HexColor(color_hex)))

    alert_table.setStyle(TableStyle(alert_style))
    story.append(alert_table)
    story.append(Spacer(1, 6 * mm))

    # ── Peta Genangan ──
    story.append(Paragraph("3. Peta Genangan & Alert Tier", styles["SectionTitle"]))

    if map_png_bytes:
        map_img = RLImage(io.BytesIO(map_png_bytes))
        # Scale agar muat halaman
        img_w = page_w
        img_h = img_w * 0.875  # rasio 8:7
        if img_h > 350:
            img_h = 350
            img_w = img_h / 0.875
        map_img.drawWidth = img_w
        map_img.drawHeight = img_h
        story.append(map_img)
    else:
        story.append(Paragraph(
            "<i>Peta tidak tersedia – jalankan pipeline lengkap untuk generate peta.</i>",
            styles["Normal"],
        ))

    story.append(Spacer(1, 4 * mm))

    # ── Tabel Desa Terdampak ──
    story.append(PageBreak())
    story.append(Paragraph("4. Detail Desa Terdampak", styles["SectionTitle"]))

    features = geojson_data.get("features", [])
    # Sort: AWAS first
    features_sorted = sorted(features, key=lambda x: -x["properties"].get("alert_tier", 0))

    village_header = [
        "No", "Desa", "Kecamatan", "Alert", "Depth\n(m)",
        "Populasi\nTerpapar", "Lead\n(jam)", "Tindakan",
    ]
    village_data = [village_header]

    col_widths = [
        page_w * 0.04,   # No
        page_w * 0.13,   # Desa
        page_w * 0.11,   # Kecamatan
        page_w * 0.08,   # Alert
        page_w * 0.07,   # Depth
        page_w * 0.09,   # Populasi
        page_w * 0.06,   # Lead
        page_w * 0.42,   # Tindakan
    ]

    for i, feat in enumerate(features_sorted):
        p = feat.get("properties", {})
        depth = p.get("flood_depth_m", p.get("flood_depth_max", 0))
        village_data.append([
            str(i + 1),
            Paragraph(str(p.get("nama_desa", "-")), styles["CellText"]),
            Paragraph(str(p.get("kecamatan", "-")), styles["CellText"]),
            p.get("alert_label", "-"),
            f"{depth:.2f}" if isinstance(depth, (int, float)) else str(depth),
            f"{p.get('pop_exposed', 0):,}",
            str(p.get("lead_time_h", "-")),
            Paragraph(str(p.get("action", "-")), styles["CellText"]),
        ])

    village_table = Table(village_data, colWidths=col_widths, repeatRows=1)
    v_style = [
        ("BACKGROUND", (0, 0), (-1, 0), HexColor("#1565C0")),
        ("TEXTCOLOR", (0, 0), (-1, 0), white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 7),
        ("FONTSIZE", (0, 1), (-1, -1), 7),
        ("ALIGN", (0, 0), (0, -1), "CENTER"),
        ("ALIGN", (3, 0), (6, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.4, grey),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [HexColor("#F5F5F5"), white]),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
    ]

    # Color-code alert column
    for row_idx in range(1, len(village_data)):
        label = village_data[row_idx][3]
        if label == "AWAS":
            v_style.append(("BACKGROUND", (3, row_idx), (3, row_idx), HexColor("#FFCDD2")))
            v_style.append(("TEXTCOLOR", (3, row_idx), (3, row_idx), HexColor("#C62828")))
        elif label == "SIAGA":
            v_style.append(("BACKGROUND", (3, row_idx), (3, row_idx), HexColor("#FFE0B2")))
            v_style.append(("TEXTCOLOR", (3, row_idx), (3, row_idx), HexColor("#E65100")))
        elif label == "WASPADA":
            v_style.append(("BACKGROUND", (3, row_idx), (3, row_idx), HexColor("#FFF9C4")))
            v_style.append(("TEXTCOLOR", (3, row_idx), (3, row_idx), HexColor("#F57F17")))

    village_table.setStyle(TableStyle(v_style))
    story.append(village_table)
    story.append(Spacer(1, 6 * mm))

    # ── Validasi (opsional) ──
    if validation_summary and validation_summary.get("metrics"):
        story.append(Paragraph("5. Validasi Model", styles["SectionTitle"]))

        metrics = validation_summary["metrics"]
        val_data = [
            ["Metrik", "Nilai", "Keterangan"],
            ["POD (Prob. of Detection)", f"{metrics.get('POD', 0):.4f}",
             "Proporsi genangan referensi yang terdeteksi model"],
            ["FAR (False Alarm Ratio)", f"{metrics.get('FAR', 0):.4f}",
             "Proporsi alarm model yang salah"],
            ["CSI (Critical Success Index)", f"{metrics.get('CSI', 0):.4f}",
             "Indeks keberhasilan (kombinasi POD & FAR)"],
            ["F1 Score", f"{metrics.get('F1', 0):.4f}",
             "Harmonic mean precision & recall"],
            ["Referensi", validation_summary.get("reference_source", "-"), ""],
        ]
        val_table = Table(val_data, colWidths=[page_w * 0.25, page_w * 0.15, page_w * 0.6])
        val_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), HexColor("#1565C0")),
            ("TEXTCOLOR", (0, 0), (-1, 0), white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("GRID", (0, 0), (-1, -1), 0.5, grey),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [HexColor("#F5F5F5"), white]),
        ]))
        story.append(val_table)
        story.append(Spacer(1, 6 * mm))

    # ── Rekomendasi Tindakan ──
    section_num = 6 if validation_summary else 5
    story.append(Paragraph(f"{section_num}. Rekomendasi Tindakan", styles["SectionTitle"]))

    recommendations = [
        ("<b>Tier 3 – AWAS:</b> Lakukan evakuasi segera untuk penduduk di zona "
         "genangan ≥1 m. Aktifkan posko darurat dan koordinasi dengan Tim SAR, "
         "TNI/POLRI, dan relawan BPBD."),
        ("<b>Tier 2 – SIAGA:</b> Instruksikan warga menyiapkan barang penting "
         "dan dokumen. Siagakan kendaraan evakuasi. Pantau tinggi muka air "
         "secara real-time."),
        ("<b>Tier 1 – WASPADA:</b> Pantau info cuaca dari BMKG dan tinggi muka air "
         "dari pos pantau. Sosialisasikan jalur evakuasi ke masyarakat. "
         "Pastikan saluran komunikasi aktif."),
        ("<b>Umum:</b> Diseminasi peringatan via SMS, WhatsApp group desa, "
         "sirine, dan media sosial. Koordinasi dengan Dinas PUPR untuk "
         "pemantauan infrastruktur kritis (jembatan, tanggul)."),
    ]

    for rec in recommendations:
        story.append(Paragraph(f"• {rec}", ParagraphStyle(
            "Rec", parent=styles["Normal"], fontSize=9, leading=12,
            spaceAfter=3 * mm, leftIndent=5 * mm,
        )))

    # ── Footer ──
    story.append(Spacer(1, 10 * mm))
    story.append(HRFlowable(width="100%", thickness=0.5, color=grey))
    story.append(Spacer(1, 2 * mm))

    footer_text = (
        f"<i>Laporan ini dibuat otomatis oleh IBF Prototype v0.1 pada {now_wib}. "
        f"Data curah hujan: JAXA GSMaP v8. Model: RRI v1.4.2. "
        f"Laporan ini bersifat indikatif dan harus dikonfirmasi dengan observasi lapangan.</i>"
    )
    story.append(Paragraph(footer_text, ParagraphStyle(
        "Footer", parent=styles["Normal"], fontSize=7, textColor=grey,
        alignment=TA_CENTER,
    )))

    # Build PDF
    doc.build(story)
    logger.info("PDF report: %s (%.1f KB)", output_path.name, output_path.stat().st_size / 1024)
    return output_path


# ═══════════════════════════════════════════════════════════════════════════
# Main
# ═══════════════════════════════════════════════════════════════════════════
def main(event_id: str) -> None:
    logger.info("=" * 70)
    logger.info("Pipeline 06 – Generate PDF Report")
    logger.info("Event ID: %s", event_id)
    logger.info("=" * 70)

    config = load_config()

    # --- Step 1: Load data ---
    logger.info("STEP 1/3: Load data")
    event_meta = load_event_meta(event_id)
    geojson_data = load_villages_geojson(event_id)
    logger.info("  Event: %s", event_meta.get("event_name", "?"))
    logger.info("  Villages: %d features", len(geojson_data.get("features", [])))

    # Load validation summary (opsional)
    validation_summary = None
    val_path = OUTPUT_DIR / "validation" / event_id / f"validation_summary_{event_id}.json"
    if val_path.exists():
        with open(val_path) as f:
            validation_summary = json.load(f)
        logger.info("  Validation summary loaded")

    # --- Step 2: Generate map ---
    logger.info("STEP 2/3: Generate peta genangan")

    # Cari depth raster
    flood_depth_path = None
    for candidate in [
        OUTPUT_DIR / "flood_depth" / event_id / f"max_depth_{event_id}.tif",
    ]:
        if candidate.exists():
            flood_depth_path = candidate
            break

    report_dir = OUTPUT_DIR / "reports" / event_id
    report_dir.mkdir(parents=True, exist_ok=True)

    map_png_path = report_dir / f"flood_map_{event_id}.png"
    map_bytes = generate_flood_map(
        geojson_data,
        flood_depth_path=flood_depth_path,
        output_path=map_png_path,
        config=config,
    )
    gc.collect()

    # --- Step 3: Generate PDF ---
    logger.info("STEP 3/3: Generate PDF")

    pdf_path = report_dir / f"IBF_Report_{event_id}.pdf"
    generate_pdf_report(
        event_id=event_id,
        event_meta=event_meta,
        geojson_data=geojson_data,
        map_png_bytes=map_bytes,
        output_path=pdf_path,
        validation_summary=validation_summary,
    )

    # Also copy to sample_event for easy access
    sample_copy = DATA_DIR / "sample_event" / "sample_report.pdf"
    import shutil
    shutil.copy2(pdf_path, sample_copy)
    logger.info("  Copied to: %s", sample_copy)

    gc.collect()
    logger.info("=" * 70)
    logger.info("Pipeline 06 selesai. ✓")
    logger.info("  PDF: %s", pdf_path)
    logger.info("=" * 70)


# ═══════════════════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Pipeline 06 – Generate laporan PDF banjir untuk BPBD",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
        Contoh:
          python 06_report_pdf.py --event-id SIKLON-SENYAR-2025-11
        """),
    )
    parser.add_argument("--event-id", required=True, help="ID kejadian banjir")

    args = parser.parse_args()

    try:
        main(args.event_id)
    except KeyboardInterrupt:
        logger.info("Dibatalkan oleh pengguna.")
        sys.exit(130)
    except Exception as exc:
        logger.exception("Pipeline 06 gagal: %s", exc)
        sys.exit(1)
    finally:
        gc.collect()
