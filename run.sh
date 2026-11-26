#!/usr/bin/env bash
# ==============================================
# IBF Prototype – Quick Start
# Jalankan: bash run.sh
# ==============================================
set -e

cd "$(dirname "$0")"

echo "🌊 IBF Flood Prototype – Starting..."
echo "   Backend : http://localhost:8000"
echo "   Frontend: http://localhost:8000 (served by FastAPI)"
echo ""

# Check Python
if ! command -v python3 &> /dev/null; then
    echo "❌ python3 tidak ditemukan. Install Python 3.9+ terlebih dahulu."
    exit 1
fi

# Check deps
python3 -c "import fastapi, uvicorn" 2>/dev/null || {
    echo "⚠️  Dependensi belum terinstal."
    echo "   Jalankan: pip install -r requirements.txt"
    exit 1
}

# Run
cd backend/api
exec python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload
