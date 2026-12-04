#!/usr/bin/env bash
# Managed Live LAN HIL worker session on Raspberry Pi 3 Model B V1.2.
# Temporarily stops pre-existing lab services and unconditionally restarts them via trap on EXIT.
set -euo pipefail

cd "$(dirname "$0")/.."
source .venv-pi/bin/activate

MAX_WAIT_S="${MAX_WAIT_S:-43200}"
STOP_FILE="/tmp/stop_hil_worker"
rm -f "$STOP_FILE"
echo "Starting managed Pi HIL worker (max ${MAX_WAIT_S}s; stop cleanly via: touch ${STOP_FILE})"

WORKER_PID=""
LAB_STOPPED=0

cleanup() {
  if [ -n "$WORKER_PID" ]; then
    kill "$WORKER_PID" 2>/dev/null || true
    wait "$WORKER_PID" 2>/dev/null || true
  fi
  if [ "$LAB_STOPPED" = "1" ]; then
    sudo -n systemctl start mariadb.service containerd.service docker.service || true
  fi
}
trap cleanup EXIT INT TERM

sudo -n systemctl stop docker.service containerd.service mariadb.service
LAB_STOPPED=1
sleep 4

python -m edge.worker \
  --package-320 weights/yolo26n_pothole_320_ncnn_model \
  --package-640 weights/yolo26n_pothole_640_ncnn_model \
  --host 0.0.0.0 \
  --port 7232 \
  --model-version "yolo26n-v1" \
  --prefer-ncnn \
  --strict-classes > runs/pi_logs/live_hil_worker.log 2>&1 &
WORKER_PID=$!

for _ in $(seq 1 "$MAX_WAIT_S"); do
  if [ -f "$STOP_FILE" ] || ! kill -0 "$WORKER_PID" 2>/dev/null; then
    break
  fi
  sleep 1
done
