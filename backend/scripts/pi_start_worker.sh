#!/usr/bin/env bash
# Start the shared ground-station HTTP edge worker on Raspberry Pi 3 Model B V1.2 for live LAN HIL runs.
# Usage:
#   ./scripts/pi_start_worker.sh                              # stock or default weights
#   STRICT=1 PKG_320=weights/pothole_320_ncnn_model PKG_640=weights/pothole_640_ncnn_model ./scripts/pi_start_worker.sh
set -euo pipefail

cd "$(dirname "$0")/.."
source .venv-pi/bin/activate

PKG_320="${PKG_320:-weights/yolov8n_320_ncnn_model}"
PKG_640="${PKG_640:-weights/yolov8n_640_ncnn_model}"
MODEL_VER="${MODEL_VER:-pothole-ncnn-v1}"
PORT="${PORT:-7232}"

EXTRA_ARGS=()
if [ "${STRICT:-0}" = "1" ]; then
  EXTRA_ARGS+=(--strict-classes)
fi

echo "Starting Pi Shared Edge Gateway Worker on 0.0.0.0:${PORT}"
echo "  320 px: ${PKG_320}"
echo "  640 px: ${PKG_640}"
echo "  IP(s):  $(hostname -I)"

exec python -m edge.worker \
  --package-320 "$PKG_320" \
  --package-640 "$PKG_640" \
  --host 0.0.0.0 \
  --port "$PORT" \
  --model-version "$MODEL_VER" \
  --prefer-ncnn \
  "${EXTRA_ARGS[@]}"
