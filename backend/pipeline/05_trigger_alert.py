"""
Pipeline Step 05 – Trigger & Disseminate Alerts
=================================================
Placeholder – akan diisi dengan:
  • Membaca output impact assessment (villages_impact.geojson)
  • Menentukan apakah trigger tercapai (threshold-based)
  • Menulis event_meta.json (lead time, ringkasan)
  • Mengirim notifikasi (email / WA / webhook) – opsional
  • Push data ke backend API agar frontend auto-refresh

Dependensi: requests, pyyaml (sudah ringan).
"""

import json
from pathlib import Path
from datetime import datetime, timezone, timedelta

DATA_DIR = Path(__file__).resolve().parent.parent.parent / "data"

WIB = timezone(timedelta(hours=7))


def build_event_meta(geojson_path: str, event_name: str, lead_time_h: int = 24) -> dict:
    """
    Baca villages_impact.geojson lalu buat ringkasan event metadata.
    """
    with open(geojson_path, "r") as f:
        gj = json.load(f)

    features = gj.get("features", [])
    summary = {"AWAS": 0, "SIAGA": 0, "WASPADA": 0}
    total_pop = 0
    for feat in features:
        p = feat["properties"]
        label = p.get("alert_label", "")
        if label in summary:
            summary[label] += 1
        total_pop += p.get("pop_exposed", 0)

    meta = {
        "event_id": f"EVT-{datetime.now(WIB).strftime('%Y%m%d%H%M')}",
        "event_name": event_name,
        "date_forecast": datetime.now(WIB).isoformat(),
        "lead_time_hours": lead_time_h,
        "affected_villages": len(features),
        "affected_population_est": total_pop,
        "alert_summary": summary,
    }
    return meta


def save_event_meta(meta: dict, output_dir: str):
    """Write event_meta.json."""
    out = Path(output_dir) / "event_meta.json"
    with open(out, "w") as f:
        json.dump(meta, f, indent=2, ensure_ascii=False)
    print(f"[05] Event meta saved → {out}")


def send_notification(meta: dict):
    """Placeholder: kirim notif ke BPBD / stakeholder."""
    raise NotImplementedError("Integrasikan Telegram/WA/email gateway.")


if __name__ == "__main__":
    print("[05] trigger_alert – placeholder, belum diimplementasi penuh.")
    print("     Gunakan build_event_meta() setelah step 04 selesai.")
