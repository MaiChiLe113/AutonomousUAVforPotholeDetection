#!/usr/bin/env bash
# Stage 1 Hardware Profiling Protocol on Raspberry Pi 3 Model B V1.2 (BCM2837B0 stock silver IHS, open-air).
# Temporarily stops pre-existing lab services (docker, containerd, mariadb) during profiling and
# unconditionally restarts them via trap on exit (never uninstalls anything).
#
# Defaults: 15 min (900s) per resolution + 5 min (300s) cooldown + 5 min (300s) HTTP c=3 bursts.
set -euo pipefail

cd "$(dirname "$0")/.."
source .venv-pi/bin/activate

PKG_640="${PKG_640:-weights/yolo26n_pothole_640_ncnn_model}"
PKG_320="${PKG_320:-weights/yolo26n_pothole_320_ncnn_model}"
FRAMES_DIR="${FRAMES_DIR:-mock/media}"
OUT_DIR="${OUT_DIR:-runs/pi_logs}"
DURATION_S="${DURATION_S:-900}"
COOLDOWN_S="${COOLDOWN_S:-300}"
HTTP_DURATION_S="${HTTP_DURATION_S:-300}"
TAG="${TAG:-yolo26n_openair}"
STOP_LAB_SERVICES="${STOP_LAB_SERVICES:-1}"

WORKER_PID=""
LAB_STOPPED=0

cleanup() {
  if [ -n "$WORKER_PID" ]; then
    kill "$WORKER_PID" 2>/dev/null || true
    wait "$WORKER_PID" 2>/dev/null || true
  fi
  if [ "$LAB_STOPPED" = "1" ]; then
    echo "=== [Cleanup] Restarting lab services (mariadb, containerd, docker) ==="
    sudo -n systemctl start mariadb.service containerd.service docker.service || true
    sleep 3
    sudo -n docker ps --format 'table {{.Names}}\t{{.Status}}' || true
  fi
}
trap cleanup EXIT

mkdir -p "$OUT_DIR"

if [ "$STOP_LAB_SERVICES" = "1" ]; then
  echo "=== [Prep] Temporarily stopping lab services (docker, containerd, mariadb) ==="
  sudo -n systemctl stop docker.service containerd.service mariadb.service
  LAB_STOPPED=1
  sleep 5
fi

echo "=== [0/4] Recording clean idle baseline telemetry ($TAG) ==="
free -h
vcgencmd measure_temp || true
vcgencmd get_throttled || true
python -c "from edge.benchmark import read_pi_telemetry; print('Idle telemetry:', read_pi_telemetry())"

log_cooldown() {
  local seconds="$1"
  local out_csv="$2"
  echo "=== Cooling down for ${seconds}s (logging 1 Hz telemetry -> ${out_csv}) ==="
  python - "$seconds" "$out_csv" <<'PY'
import csv, sys, time
from pathlib import Path
from edge.benchmark import read_pi_telemetry

dur = float(sys.argv[1])
out = Path(sys.argv[2])
out.parent.mkdir(parents=True, exist_ok=True)
t0 = time.perf_counter()
with out.open("w", newline="", encoding="utf-8") as fh:
    w = csv.writer(fh)
    w.writerow(["elapsed_s", "req_id", "imgsz", "latency_ms", "queue_wait_ms", "temp_c", "cpu_freq_mhz", "throttled_hex", "rss_mb", "concurrency", "detections"])
    idx = 0
    while True:
        elapsed = time.perf_counter() - t0
        tel = read_pi_telemetry()
        w.writerow([round(elapsed, 3), idx, 0, 0.0, 0.0, tel.get("temp_c"), tel.get("cpu_freq_mhz"), tel.get("throttled_hex"), tel.get("rss_mb"), 0, 0])
        fh.flush()
        idx += 1
        if elapsed >= dur:
            break
        time.sleep(max(0.0, min(1.0, dur - elapsed)))
PY
}

echo "=== [1/4] Sustained 640 px NCNN thermal burst (${DURATION_S}s) ==="
python -m edge.benchmark \
  --package "$PKG_640" \
  --frames "$FRAMES_DIR" \
  --imgsz 640 \
  --warmup 5 \
  --duration-s "$DURATION_S" \
  --prefer-ncnn \
  --device "pi3b-${TAG}-640" \
  --csv-out "${OUT_DIR}/pi_stage1_${TAG}_640.csv"

log_cooldown "$COOLDOWN_S" "${OUT_DIR}/pi_stage1_${TAG}_cooldown_640.csv"

echo "=== [2/4] Sustained 320 px NCNN thermal burst (${DURATION_S}s) ==="
python -m edge.benchmark \
  --package "$PKG_320" \
  --frames "$FRAMES_DIR" \
  --imgsz 320 \
  --warmup 5 \
  --duration-s "$DURATION_S" \
  --prefer-ncnn \
  --device "pi3b-${TAG}-320" \
  --csv-out "${OUT_DIR}/pi_stage1_${TAG}_320.csv"

log_cooldown "$COOLDOWN_S" "${OUT_DIR}/pi_stage1_${TAG}_cooldown_320.csv"

echo "=== [3/4] Starting shared HTTP gateway worker (320 + 640 preloaded, strict_classes) ==="
python -m edge.worker \
  --package-320 "$PKG_320" \
  --package-640 "$PKG_640" \
  --host 127.0.0.1 \
  --port 7232 \
  --model-version "yolo26n-v1" \
  --prefer-ncnn \
  --strict-classes &
WORKER_PID=$!
python - <<'PY'
import time, httpx
for _ in range(60):
    try:
        r = httpx.get("http://127.0.0.1:7232/health", timeout=2.0)
        if r.status_code == 200:
            print("Worker ready:", r.json(), flush=True)
            break
    except Exception:
        pass
    time.sleep(1.0)
else:
    raise SystemExit("Worker failed to become healthy within 60s")
PY

echo "=== [4/4] Shared-gateway HTTP concurrency=3 bursts (${HTTP_DURATION_S}s each) ==="
python -m edge.benchmark \
  --http-url "http://127.0.0.1:7232" \
  --frames "$FRAMES_DIR" \
  --imgsz 640 \
  --concurrency 3 \
  --duration-s "$HTTP_DURATION_S" \
  --device "pi3b-${TAG}-http640" \
  --csv-out "${OUT_DIR}/pi_stage1_${TAG}_http_c3_640.csv"

log_cooldown "$COOLDOWN_S" "${OUT_DIR}/pi_stage1_${TAG}_cooldown_http640.csv"

python -m edge.benchmark \
  --http-url "http://127.0.0.1:7232" \
  --frames "$FRAMES_DIR" \
  --imgsz 320 \
  --concurrency 3 \
  --duration-s "$HTTP_DURATION_S" \
  --device "pi3b-${TAG}-http320" \
  --csv-out "${OUT_DIR}/pi_stage1_${TAG}_http_c3_320.csv"

echo "=== Stage 1 profiling complete! ==="
ls -lh "${OUT_DIR}"
