#!/usr/bin/env bash
# Stage 1 Enclosed Hardware Profiling Protocol on Raspberry Pi 3 Model B V1.2 (closed plastic box, 25 C room).
# Coldest-to-hottest order (1T -> 2T -> 4T) so every active leg starts cool (< 60 C) for high-SNR RC fits.
# Temporarily stops pre-existing lab services (docker, containerd, mariadb) and restarts them on exit.
set -euo pipefail

cd "$(dirname "$0")/.."
source .venv-pi/bin/activate

PKG_320="${PKG_320:-weights/yolo26n_pothole_320_ncnn_model}"
FRAMES_DIR="${FRAMES_DIR:-mock/media}"
OUT_DIR="${OUT_DIR:-runs/pi_logs}"
TAG="${TAG:-yolo26n_enclosed}"

LAB_STOPPED=0
cleanup() {
  if [ "$LAB_STOPPED" = "1" ]; then
    echo "=== [Cleanup] Restarting lab services (mariadb, containerd, docker) ==="
    sudo -n systemctl start mariadb.service containerd.service docker.service || true
    sleep 3
    systemctl is-active docker.service containerd.service mariadb.service || true
  fi
}
trap cleanup EXIT INT TERM HUP

mkdir -p "$OUT_DIR"

echo "=== [Prep] Temporarily stopping lab services (docker, containerd, mariadb) ==="
sudo -n systemctl stop docker.service containerd.service mariadb.service
LAB_STOPPED=1
sleep 4

echo "=== [Baseline] Clean idle telemetry ($TAG) ==="
free -h
vcgencmd measure_temp || true
vcgencmd get_throttled || true
python -c "from edge.benchmark import read_pi_telemetry; print('Idle telemetry:', read_pi_telemetry())"

log_cooldown() {
  local seconds="$1"
  local out_csv="$2"
  echo "=== Logging 1 Hz idle/cooldown for ${seconds}s -> ${out_csv} ==="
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

echo "=== [0/3] Enclosed idle baseline (60s) ==="
log_cooldown 60 "${OUT_DIR}/pi_stage1_${TAG}_idle_init.csv"

echo "=== [1/3] Enclosed 320 px @ 1-thread sustained burst (360s) ==="
python -m edge.benchmark \
  --package "$PKG_320" \
  --frames "$FRAMES_DIR" \
  --imgsz 320 \
  --num-threads 1 \
  --warmup 5 \
  --duration-s 360 \
  --prefer-ncnn \
  --device "pi3b-${TAG}-320-1t" \
  --csv-out "${OUT_DIR}/pi_stage1_${TAG}_320_1t.csv"

log_cooldown 180 "${OUT_DIR}/pi_stage1_${TAG}_cooldown_1t.csv"

echo "=== [2/3] Enclosed 320 px @ 2-thread sustained burst (420s) ==="
python -m edge.benchmark \
  --package "$PKG_320" \
  --frames "$FRAMES_DIR" \
  --imgsz 320 \
  --num-threads 2 \
  --warmup 5 \
  --duration-s 420 \
  --prefer-ncnn \
  --device "pi3b-${TAG}-320-2t" \
  --csv-out "${OUT_DIR}/pi_stage1_${TAG}_320_2t.csv"

log_cooldown 210 "${OUT_DIR}/pi_stage1_${TAG}_cooldown_2t.csv"

echo "=== [3/3] Enclosed 320 px @ 4-thread sustained burst (420s) ==="
python -m edge.benchmark \
  --package "$PKG_320" \
  --frames "$FRAMES_DIR" \
  --imgsz 320 \
  --num-threads 4 \
  --warmup 5 \
  --duration-s 420 \
  --prefer-ncnn \
  --device "pi3b-${TAG}-320-4t" \
  --csv-out "${OUT_DIR}/pi_stage1_${TAG}_320_4t.csv"

log_cooldown 240 "${OUT_DIR}/pi_stage1_${TAG}_cooldown_4t.csv"

echo "=== Enclosed Stage 1 profiling complete! ==="
ls -lh "${OUT_DIR}"/*${TAG}*
