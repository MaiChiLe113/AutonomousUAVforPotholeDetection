#!/usr/bin/env bash
# Stage 1 extension on Raspberry Pi 3 Model B V1.2: 320 px @ 2-thread NCNN thermal & latency profile.
# Temporarily stops lab services and unconditionally restarts them via trap on EXIT/INT/TERM.
set -euo pipefail

cd "$(dirname "$0")/.."
source .venv-pi/bin/activate

PKG_320="${PKG_320:-weights/yolo26n_pothole_320_ncnn_model}"
FRAMES_DIR="${FRAMES_DIR:-mock/media}"
OUT_DIR="${OUT_DIR:-runs/pi_logs}"
DURATION_S="${DURATION_S:-360}"
COOLDOWN_S="${COOLDOWN_S:-240}"
TARGET_TEMP_C="${TARGET_TEMP_C:-52.5}"
TAG="${TAG:-yolo26n_openair}"

LAB_STOPPED=0
cleanup() {
  if [ "$LAB_STOPPED" = "1" ]; then
    echo "=== [Cleanup] Restarting lab services (mariadb, containerd, docker) ==="
    sudo -n systemctl start mariadb.service containerd.service docker.service || true
    sleep 3
    systemctl is-active docker.service containerd.service mariadb.service || true
  fi
}
trap cleanup EXIT INT TERM

sudo -n systemctl stop docker.service containerd.service mariadb.service
LAB_STOPPED=1
sleep 4

echo "=== Waiting for Pi temp <= ${TARGET_TEMP_C} C ==="
python - "$TARGET_TEMP_C" <<'PY'
import sys, time
from edge.benchmark import read_pi_telemetry
thr = float(sys.argv[1])
t0 = time.monotonic()
while True:
    tel = read_pi_telemetry()
    t = tel.get("temp_c")
    print(f"t={time.monotonic()-t0:.0f}s temp={t}C", flush=True)
    if t is None or t <= thr or (time.monotonic() - t0) >= 240.0:
        break
    time.sleep(5.0)
PY

echo "=== [1/2] Sustained 320 px @ 2-thread NCNN thermal burst (${DURATION_S}s) ==="
python -m edge.benchmark \
  --package "$PKG_320" \
  --frames "$FRAMES_DIR" \
  --imgsz 320 \
  --num-threads 2 \
  --warmup 5 \
  --duration-s "$DURATION_S" \
  --prefer-ncnn \
  --device "pi3b-${TAG}-320-2t" \
  --csv-out "${OUT_DIR}/pi_stage1_${TAG}_320_2t.csv"

echo "=== [2/2] Passive cooldown (${COOLDOWN_S}s) ==="
python - "$COOLDOWN_S" "${OUT_DIR}/pi_stage1_${TAG}_cooldown_320_2t.csv" <<'PY'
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

echo "=== 2-thread profiling complete ==="
ls -lh "${OUT_DIR}"/*320_2t*
