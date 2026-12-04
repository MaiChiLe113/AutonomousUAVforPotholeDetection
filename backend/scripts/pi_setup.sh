#!/usr/bin/env bash
# Turnkey setup for Raspberry Pi 3 Model B V1.2 (64-bit Raspberry Pi OS Lite, 1 GB RAM).
# Installs ONLY lightweight bare-NCNN + FastAPI dependencies (NO PyTorch / Ultralytics).
set -euo pipefail

cd "$(dirname "$0")/.."

echo "=== Pi Hardware Info ==="
uname -a
free -h
if command -v vcgencmd >/dev/null 2>&1; then
  vcgencmd measure_temp || true
  vcgencmd get_throttled || true
fi

echo "=== Installing system prerequisites ==="
sudo apt-get update -y
sudo apt-get install -y python3-venv python3-dev libjpeg-dev zlib1g-dev libopenblas-dev

echo "=== Creating .venv-pi ==="
python3 -m venv .venv-pi
source .venv-pi/bin/activate
python -m pip install --upgrade pip wheel

echo "=== Installing bare NCNN + FastAPI worker dependencies ==="
pip install --no-cache-dir \
  ncnn \
  numpy \
  pillow \
  pyyaml \
  pydantic \
  python-dotenv \
  fastapi \
  uvicorn \
  httpx

echo "=== Verifying bare NCNN import & telemetry ==="
python -c "import ncnn, PIL, numpy, fastapi, uvicorn; print('ncnn OK:', ncnn.__file__)"
python -c "from edge.benchmark import read_pi_telemetry; print('Pi telemetry:', read_pi_telemetry())"
echo "=== Setup complete! Next: run ./scripts/pi_run_stage1.sh ==="
