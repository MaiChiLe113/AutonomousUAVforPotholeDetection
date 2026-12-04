"""Edge benchmark and deployment checks (§3.4 Table 3.8, docs/fleet-plan.md §7 Phase 6). Owner: Hoan."""

from __future__ import annotations

import argparse
import base64
import csv
import math
import statistics
import subprocess
import threading
import time
import tracemalloc
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from config import DATA, EXPORT, INFER, ROOT, UAV, ExportConfig

_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png"}


@dataclass
class BenchmarkResult:
    device: str
    median_latency_ms: float
    p95_latency_ms: float
    throughput_fps: float
    peak_memory_mb: float
    max_temperature_c: float | None
    crashes: int


@dataclass
class TimeSeriesSample:
    elapsed_s: float
    req_id: int
    imgsz: int
    latency_ms: float
    queue_wait_ms: float
    temp_c: float | None
    cpu_freq_mhz: float | None
    throttled_hex: str | None
    rss_mb: float
    concurrency: int
    detections: int


def _read_cpu_freq_mhz() -> float | None:
    freq_path = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
    if freq_path.is_file():
        try:
            return round(float(freq_path.read_text().strip()) / 1000.0, 1)
        except ValueError:
            return None
    return None


def _read_throttled_hex() -> str | None:
    """Read Raspberry Pi firmware throttling flags via `vcgencmd get_throttled` when available."""
    try:
        proc = subprocess.run(
            ["vcgencmd", "get_throttled"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    text = proc.stdout.strip()
    if "=" in text:
        return text.split("=", 1)[1].strip()
    return text or None


def read_pi_telemetry() -> dict[str, Any]:
    """Snapshot Raspberry Pi SoC temperature, CPU frequency, throttling flags, and process RSS."""
    return {
        "temp_c": _read_cpu_temp_c(),
        "cpu_freq_mhz": _read_cpu_freq_mhz(),
        "throttled_hex": _read_throttled_hex(),
        "rss_mb": _read_memory_mb(),
    }


def _collect_frames(frames_dir: Path) -> list[Path]:
    frames = sorted(
        p for p in Path(frames_dir).iterdir() if p.is_file() and p.suffix.lower() in _IMAGE_SUFFIXES
    )
    if not frames:
        raise ValueError(f"No image frames found in {frames_dir}")
    return frames


def _read_memory_mb() -> float:
    status_path = Path("/proc/self/status")
    if status_path.is_file():
        for line in status_path.read_text(errors="ignore").splitlines():
            if line.startswith(("VmHWM:", "VmRSS:")):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return round(int(parts[1]) / 1024.0, 2)
    if tracemalloc.is_tracing():
        _, peak_bytes = tracemalloc.get_traced_memory()
        return round(peak_bytes / (1024.0 * 1024.0), 2)
    return 0.0


def _read_cpu_temp_c() -> float | None:
    thermal_path = Path("/sys/class/thermal/thermal_zone0/temp")
    if thermal_path.is_file():
        try:
            return round(float(thermal_path.read_text().strip()) / 1000.0, 1)
        except ValueError:
            return None
    return None


def _load_ncnn_metadata(package_path: Path) -> tuple[dict[int, str], bool]:
    """Load `(names_dict, end2end_flag)` from Ultralytics NCNN `metadata.yaml`."""
    meta_dir = package_path if package_path.is_dir() else package_path.parent
    meta_file = meta_dir / "metadata.yaml"
    if not meta_file.is_file():
        return {}, False
    try:
        meta = yaml.safe_load(meta_file.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}, False
    raw_names = meta.get("names")
    names: dict[int, str] = {}
    if isinstance(raw_names, dict):
        names = {int(k): str(v) for k, v in raw_names.items()}
    elif isinstance(raw_names, list):
        names = {idx: str(name) for idx, name in enumerate(raw_names)}
    end2end = bool(meta.get("end2end", False))
    return names, end2end


def _load_ncnn_names(package_path: Path) -> dict[int, str]:
    names, _ = _load_ncnn_metadata(package_path)
    return names


def _decode_rgb_frame(frame: Path) -> tuple[bytes, int, int]:
    try:
        from PIL import Image

        with Image.open(frame) as img:
            rgb = img.convert("RGB")
            orig_w, orig_h = rgb.size
            return rgb.tobytes(), orig_w, orig_h
    except ImportError:
        pass

    try:
        import cv2  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "Pillow or OpenCV is required to decode image frames for bare ncnn; install 'pillow' or 'opencv-python'."
        ) from exc

    bgr = cv2.imread(str(frame))
    if bgr is None:
        raise ValueError(f"Could not decode image frame: {frame}")
    orig_h, orig_w = bgr.shape[:2]
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    return rgb.tobytes(), int(orig_w), int(orig_h)


def _letterbox_rgb_frame(frame: Path, imgsz: int) -> tuple[bytes, int, int, float, float, float]:
    """Decode and aspect-ratio-preserving letterbox resize to `(imgsz, imgsz)` with (114, 114, 114) pad.

    Prefers OpenCV `INTER_LINEAR` (matching Ultralytics training/validation preprocessing identically).
    Falls back to Pillow raw decode + `ncnn` resize when OpenCV is absent (e.g., headless Pi 3B).
    Returns `(rgb_bytes, orig_w, orig_h, gain, pad_x, pad_y)`.
    """
    try:
        import cv2  # type: ignore[import-not-found]

        bgr = cv2.imread(str(frame))
        if bgr is not None:
            orig_h, orig_w = bgr.shape[:2]
            gain = min(imgsz / orig_w, imgsz / orig_h)
            new_w = max(1, int(round(orig_w * gain)))
            new_h = max(1, int(round(orig_h * gain)))
            pad_x = (imgsz - new_w) / 2.0
            pad_y = (imgsz - new_h) / 2.0
            resized = cv2.resize(bgr, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
            top, bottom = int(round(pad_y - 0.1)), int(round(pad_y + 0.1))
            left, right = int(round(pad_x - 0.1)), int(round(pad_x + 0.1))
            bordered = cv2.copyMakeBorder(resized, top, bottom, left, right, cv2.BORDER_CONSTANT, value=(114, 114, 114))
            if bordered.shape[0] != imgsz or bordered.shape[1] != imgsz:
                bordered = cv2.resize(bordered, (imgsz, imgsz), interpolation=cv2.INTER_LINEAR)
            rgb = cv2.cvtColor(bordered, cv2.COLOR_BGR2RGB)
            return rgb.tobytes(), int(orig_w), int(orig_h), gain, pad_x, pad_y
    except ImportError:
        pass

    from PIL import Image

    with Image.open(frame) as img:
        rgb = img.convert("RGB")
        orig_w, orig_h = rgb.size
        gain = min(imgsz / orig_w, imgsz / orig_h)
        new_w = max(1, int(round(orig_w * gain)))
        new_h = max(1, int(round(orig_h * gain)))
        pad_x = (imgsz - new_w) / 2.0
        pad_y = (imgsz - new_h) / 2.0
        try:
            import ncnn  # type: ignore[import-not-found]
            import numpy as np

            mat_r = ncnn.Mat.from_pixels_resize(
                rgb.tobytes(), ncnn.Mat.PixelType.PIXEL_RGB, orig_w, orig_h, new_w, new_h
            )
            # NCNN Mat is CHW float32 [0..255]; assemble HWC uint8 letterbox canvas matching cv2.INTER_LINEAR.
            hwc = np.clip(np.transpose(np.asarray(mat_r), (1, 2, 0)), 0, 255).astype(np.uint8)
            canvas_arr = np.full((imgsz, imgsz, 3), 114, dtype=np.uint8)
            y0, x0 = int(round(pad_y - 0.1)), int(round(pad_x - 0.1))
            canvas_arr[y0 : y0 + new_h, x0 : x0 + new_w] = hwc
            return canvas_arr.tobytes(), orig_w, orig_h, gain, pad_x, pad_y
        except ImportError:
            resized = rgb.resize((new_w, new_h), Image.Resampling.BILINEAR)
            canvas = Image.new("RGB", (imgsz, imgsz), (114, 114, 114))
            canvas.paste(resized, (int(round(pad_x - 0.1)), int(round(pad_y - 0.1))))
            return canvas.tobytes(), orig_w, orig_h, gain, pad_x, pad_y


def _nms_xyxy(boxes: Any, scores: Any, iou_thres: float) -> list[int]:
    import numpy as np

    order = np.argsort(scores)[::-1].tolist()
    keep: list[int] = []
    while order:
        i = order.pop(0)
        keep.append(i)
        if not order:
            break
        rest = np.asarray(order, dtype=np.int64)
        xx1 = np.maximum(boxes[i, 0], boxes[rest, 0])
        yy1 = np.maximum(boxes[i, 1], boxes[rest, 1])
        xx2 = np.minimum(boxes[i, 2], boxes[rest, 2])
        yy2 = np.minimum(boxes[i, 3], boxes[rest, 3])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        area_i = max(0.0, float((boxes[i, 2] - boxes[i, 0]) * (boxes[i, 3] - boxes[i, 1])))
        area_rest = np.maximum(0.0, (boxes[rest, 2] - boxes[rest, 0]) * (boxes[rest, 3] - boxes[rest, 1]))
        union = area_i + area_rest - inter
        ious = np.where(union > 0.0, inter / union, 0.0)
        order = [int(idx) for idx, iou in zip(order, ious, strict=False) if float(iou) <= iou_thres]
    return keep


def _unscale_xyxy(
    boxes: Any,
    *,
    orig_w: int,
    orig_h: int,
    imgsz: int,
    gain: float | None = None,
    pad_x: float = 0.0,
    pad_y: float = 0.0,
) -> Any:
    import numpy as np

    out = boxes.astype(np.float32, copy=True)
    if gain is not None and gain > 0.0:
        out[:, [0, 2]] = (out[:, [0, 2]] - pad_x) / gain
        out[:, [1, 3]] = (out[:, [1, 3]] - pad_y) / gain
    else:
        out[:, [0, 2]] *= float(orig_w) / float(imgsz)
        out[:, [1, 3]] *= float(orig_h) / float(imgsz)
    out[:, [0, 2]] = np.clip(out[:, [0, 2]], 0.0, float(orig_w))
    out[:, [1, 3]] = np.clip(out[:, [1, 3]], 0.0, float(orig_h))
    return out


def _threshold_for_class(label: str, conf_thres: float, conf_thresholds: dict[str, float] | None) -> float:
    if conf_thresholds and label in conf_thresholds:
        return float(conf_thresholds[label])
    return float(conf_thres)


def _parse_yolov8_ncnn_output(
    raw_out: Any,
    orig_w: int,
    orig_h: int,
    imgsz: int,
    names: dict[int, str],
    *,
    conf_thres: float = 0.25,
    iou_thres: float = 0.45,
    conf_thresholds: dict[str, float] | None = None,
    end2end: bool = False,
    gain: float | None = None,
    pad_x: float = 0.0,
    pad_y: float = 0.0,
) -> list[dict]:
    """Decode both standard YOLOv8/YOLO26 `(4+nc, N)` and end-to-end NMS-free `(N, 6)` NCNN outputs."""
    try:
        import numpy as np
    except ImportError:
        return []

    arr = np.asarray(raw_out, dtype=np.float32)
    while arr.ndim > 2 and arr.shape[0] == 1:
        arr = arr[0]
    if arr.ndim != 2:
        return []

    expected_c = 4 + len(names) if names else None
    min_conf = min(conf_thresholds.values()) if conf_thresholds else conf_thres

    # Detect end-to-end NMS-free `(N, 6)` or `(6, N)` `[x1, y1, x2, y2, score, cls_id]` format (e.g., YOLO26n end2end).
    is_e2e_shape = (arr.shape[1] == 6 and expected_c != 6) or (arr.shape[0] == 6 and expected_c != 6)
    if end2end or (is_e2e_shape and expected_c is not None and expected_c not in arr.shape):
        preds = arr if arr.shape[1] == 6 else arr.T
        if preds.shape[0] < 1 or preds.shape[1] < 6:
            return []
        scores = preds[:, 4]
        mask = scores >= min_conf
        if not np.any(mask):
            return []
        preds = preds[mask]
        boxes = _unscale_xyxy(
            preds[:, :4], orig_w=orig_w, orig_h=orig_h, imgsz=imgsz, gain=gain, pad_x=pad_x, pad_y=pad_y
        )
        detections: list[dict] = []
        for idx in range(len(preds)):
            cid = int(round(float(preds[idx, 5])))
            label = str(names.get(cid, f"class_{cid}"))
            score = float(preds[idx, 4])
            if score < _threshold_for_class(label, conf_thres, conf_thresholds):
                continue
            detections.append(
                {
                    "cls": label,
                    "confidence": round(score, 4),
                    "box_xyxy": [round(float(v), 2) for v in boxes[idx].tolist()],
                }
            )
        detections.sort(key=lambda d: d["confidence"], reverse=True)
        return detections

    if expected_c is not None and arr.shape[0] == expected_c and arr.shape[1] != expected_c:
        preds = arr.T
    elif expected_c is not None and arr.shape[1] == expected_c and arr.shape[0] != expected_c:
        preds = arr
    else:
        preds = arr.T if arr.shape[0] <= arr.shape[1] else arr

    if preds.shape[0] < 1 or preds.shape[1] < 5:
        return []
    cls_scores = preds[:, 4:]
    if cls_scores.shape[1] == 0:
        return []

    cls_ids = np.argmax(cls_scores, axis=1)
    scores = cls_scores[np.arange(len(preds)), cls_ids]
    mask = scores >= min_conf
    if not np.any(mask):
        return []

    preds = preds[mask]
    cls_ids = cls_ids[mask]
    scores = scores[mask]

    cx, cy, bw, bh = preds[:, 0], preds[:, 1], preds[:, 2], preds[:, 3]
    raw_xyxy = np.stack([cx - bw / 2.0, cy - bh / 2.0, cx + bw / 2.0, cy + bh / 2.0], axis=1)
    boxes = _unscale_xyxy(raw_xyxy, orig_w=orig_w, orig_h=orig_h, imgsz=imgsz, gain=gain, pad_x=pad_x, pad_y=pad_y)

    detections = []
    for cid in np.unique(cls_ids):
        label = str(names.get(int(cid), f"class_{int(cid)}"))
        cls_thr = _threshold_for_class(label, conf_thres, conf_thresholds)
        cls_idx = np.where((cls_ids == cid) & (scores >= cls_thr))[0]
        if len(cls_idx) == 0:
            continue
        kept = _nms_xyxy(boxes[cls_idx], scores[cls_idx], iou_thres)
        for k in kept:
            idx = int(cls_idx[k])
            detections.append(
                {
                    "cls": label,
                    "confidence": round(float(scores[idx]), 4),
                    "box_xyxy": [round(float(v), 2) for v in boxes[idx].tolist()],
                }
            )
    detections.sort(key=lambda d: d["confidence"], reverse=True)
    return detections


_parse_yolo_ncnn_output = _parse_yolov8_ncnn_output


def _build_runner(
    package_path: Path,
    device: str,
    imgsz: int,
    *,
    prefer_ncnn: bool = False,
    conf_thresholds: dict[str, float] | None = None,
    num_threads: int | None = None,
    iou_thres: float | None = None,
) -> Callable[[Path], list[dict]]:
    """Build an inference callable, preferring Ultralytics and falling back to bare `ncnn` on Pi."""
    names_meta, end2end_meta = _load_ncnn_metadata(package_path)
    effective_thresholds = conf_thresholds
    if effective_thresholds is None and names_meta and set(names_meta.values()) <= set(DATA.classes):
        effective_thresholds = dict(INFER.conf_thresholds)
    effective_iou = float(INFER.iou if iou_thres is None else iou_thres)

    if not prefer_ncnn:
        try:
            from ultralytics import YOLO

            model = YOLO(str(package_path), task="detect") if package_path.is_dir() else YOLO(str(package_path))
            yolo_device = (
                device
                if device in ("cpu", "mps") or device.isdigit() or device.startswith("cuda")
                else "cpu"
            )
            min_conf = min(effective_thresholds.values()) if effective_thresholds else 0.25

            def _run_ultralytics(frame: Path) -> list[dict]:
                results = model.predict(str(frame), imgsz=imgsz, conf=min_conf, device=yolo_device, verbose=False)
                out: list[dict] = []
                for res in results:
                    names = getattr(res, "names", {}) or {}
                    boxes = getattr(res, "boxes", None)
                    if boxes is None:
                        continue
                    xyxy_rows = boxes.xyxy.tolist() if hasattr(boxes.xyxy, "tolist") else list(boxes.xyxy)
                    conf_rows = boxes.conf.tolist() if hasattr(boxes.conf, "tolist") else list(boxes.conf)
                    cls_rows = boxes.cls.tolist() if hasattr(boxes.cls, "tolist") else list(boxes.cls)
                    for xyxy, conf, cls_val in zip(xyxy_rows, conf_rows, cls_rows, strict=False):
                        cid = int(cls_val)
                        label = str(
                            names.get(cid, str(cid))
                            if isinstance(names, dict)
                            else (names[cid] if 0 <= cid < len(names) else str(cid))
                        )
                        cls_thr = _threshold_for_class(label, min_conf, effective_thresholds)
                        if float(conf) < cls_thr:
                            continue
                        out.append(
                            {
                                "cls": label,
                                "confidence": round(float(conf), 4),
                                "box_xyxy": [round(float(v), 2) for v in xyxy],
                            }
                        )
                return out

            return _run_ultralytics
        except ImportError:
            pass

    try:
        import ncnn  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "Neither ultralytics nor ncnn Python runtime is installed; install '.[ml]' or 'ncnn'."
        ) from exc

    params = sorted(package_path.glob("*.param")) if package_path.is_dir() else [package_path.with_suffix(".param")]
    bins = sorted(package_path.glob("*.bin")) if package_path.is_dir() else [package_path.with_suffix(".bin")]
    if not params or not bins or not params[0].is_file() or not bins[0].is_file():
        raise FileNotFoundError(f"Expected .param and .bin NCNN files in {package_path}")

    net = ncnn.Net()
    net.opt.use_vulkan_compute = False
    if num_threads is not None and num_threads > 0:
        net.opt.num_threads = int(num_threads)
    net.load_param(str(params[0]))
    net.load_model(str(bins[0]))

    def _run_ncnn(frame: Path) -> list[dict]:
        rgb_bytes, orig_w, orig_h, gain, pad_x, pad_y = _letterbox_rgb_frame(frame, imgsz)
        mat = ncnn.Mat.from_pixels(rgb_bytes, ncnn.Mat.PixelType.PIXEL_RGB, imgsz, imgsz)
        mat.substract_mean_normalize([0.0, 0.0, 0.0], [1.0 / 255.0, 1.0 / 255.0, 1.0 / 255.0])
        ex = net.create_extractor()
        ex.input("in0", mat)
        _, out = ex.extract("out0")
        return _parse_yolov8_ncnn_output(
            out,
            orig_w,
            orig_h,
            imgsz,
            names_meta,
            conf_thresholds=effective_thresholds,
            iou_thres=effective_iou,
            end2end=end2end_meta,
            gain=gain,
            pad_x=pad_x,
            pad_y=pad_y,
        )

    return _run_ncnn


def benchmark(
    package_path: Path,
    frames_dir: Path,
    device: str = "cpu",
    cfg: ExportConfig = EXPORT,
    *,
    infer_fn: Callable[[Path], Any] | None = None,
    prefer_ncnn: bool = False,
) -> BenchmarkResult:
    """Warm up `cfg.warmup_runs`, then time `cfg.benchmark_runs` over the recorded frames."""
    frames = _collect_frames(frames_dir)
    runner = infer_fn or _build_runner(package_path, device, cfg.imgsz, prefer_ncnn=prefer_ncnn)

    started_trace = not tracemalloc.is_tracing()
    if started_trace:
        tracemalloc.start()
    try:
        for i in range(max(0, cfg.warmup_runs)):
            runner(frames[i % len(frames)])

        latencies_ms: list[float] = []
        crashes = 0
        max_temp = _read_cpu_temp_c()
        peak_mem = _read_memory_mb()

        for i in range(max(1, cfg.benchmark_runs)):
            frame = frames[i % len(frames)]
            t0 = time.perf_counter()
            try:
                runner(frame)
            except Exception:
                crashes += 1
            else:
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            peak_mem = max(peak_mem, _read_memory_mb())
            temp = _read_cpu_temp_c()
            if temp is not None:
                max_temp = temp if max_temp is None else max(max_temp, temp)
    finally:
        if started_trace:
            tracemalloc.stop()

    if latencies_ms:
        ordered = sorted(latencies_ms)
        median_ms = round(statistics.median(ordered), 3)
        p95_idx = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
        p95_ms = round(ordered[p95_idx], 3)
        fps = round(1000.0 / median_ms, 2) if median_ms > 0 else 0.0
    else:
        median_ms = p95_ms = fps = 0.0

    return BenchmarkResult(
        device=device,
        median_latency_ms=median_ms,
        p95_latency_ms=p95_ms,
        throughput_fps=fps,
        peak_memory_mb=round(peak_mem, 2),
        max_temperature_c=max_temp,
        crashes=crashes,
    )


def stability_test(
    package_path: Path,
    frames_dir: Path,
    cfg: ExportConfig = EXPORT,
    *,
    infer_fn: Callable[[Path], Any] | None = None,
    duration_s: float | None = None,
    prefer_ncnn: bool = False,
) -> bool:
    """Run continuous detection for `cfg.stability_minutes` (or `duration_s`); pass if no crash."""
    frames = _collect_frames(frames_dir)
    runner = infer_fn or _build_runner(package_path, "cpu", cfg.imgsz, prefer_ncnn=prefer_ncnn)
    span_s = float(cfg.stability_minutes * 60.0 if duration_s is None else duration_s)
    deadline = time.monotonic() + max(0.0, span_s)
    idx = 0

    while True:
        try:
            runner(frames[idx % len(frames)])
        except Exception:
            return False
        idx += 1
        if time.monotonic() >= deadline:
            break
    return True


def format_benchmark_table(results: list[BenchmarkResult]) -> str:
    """Format edge benchmark measurements as a markdown table."""
    header = (
        "| Device | Median (ms) | p95 (ms) | Throughput (FPS) | Peak memory (MB) | Max temp (°C) | Crashes |\n"
        "|---|---:|---:|---:|---:|---:|---:|"
    )
    rows = [
        f"| {r.device} | {r.median_latency_ms:.2f} | {r.p95_latency_ms:.2f} | {r.throughput_fps:.2f} "
        f"| {r.peak_memory_mb:.2f} | {'N/A' if r.max_temperature_c is None else f'{r.max_temperature_c:.1f}'} "
        f"| {r.crashes} |"
        for r in results
    ]
    return "\n".join([header, *rows])


def write_timeseries_csv(samples: list[TimeSeriesSample], csv_path: Path) -> Path:
    """Write per-request thermal & latency time-series samples to CSV."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "elapsed_s",
        "req_id",
        "imgsz",
        "latency_ms",
        "queue_wait_ms",
        "temp_c",
        "cpu_freq_mhz",
        "throttled_hex",
        "rss_mb",
        "concurrency",
        "detections",
    ]
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for s in samples:
            writer.writerow(asdict(s))
    return csv_path


def _summarize_samples(samples: list[TimeSeriesSample], device: str, crashes: int) -> BenchmarkResult:
    lats = sorted(s.latency_ms for s in samples)
    if lats:
        median_ms = round(statistics.median(lats), 3)
        p95_idx = min(len(lats) - 1, max(0, math.ceil(0.95 * len(lats)) - 1))
        p95_ms = round(lats[p95_idx], 3)
        fps = round(1000.0 / median_ms, 2) if median_ms > 0 else 0.0
    else:
        median_ms = p95_ms = fps = 0.0
    temps = [s.temp_c for s in samples if s.temp_c is not None]
    peak_mem = max((s.rss_mb for s in samples), default=0.0)
    return BenchmarkResult(
        device=device,
        median_latency_ms=median_ms,
        p95_latency_ms=p95_ms,
        throughput_fps=fps,
        peak_memory_mb=round(peak_mem, 2),
        max_temperature_c=max(temps) if temps else None,
        crashes=crashes,
    )


def profile_thermal_burst(
    package_path: Path,
    frames_dir: Path,
    *,
    imgsz: int = EXPORT.imgsz,
    duration_s: float = 60.0,
    max_runs: int | None = None,
    warmup_runs: int = EXPORT.warmup_runs,
    device: str = "pi3b-v1.2-ncnn",
    csv_out: Path | None = None,
    infer_fn: Callable[[Path], Any] | None = None,
    prefer_ncnn: bool = True,
    num_threads: int | None = None,
) -> tuple[BenchmarkResult, list[TimeSeriesSample]]:
    """Run sustained local inference and log per-frame latency, temperature, CPU freq, and throttle flags."""
    frames = _collect_frames(frames_dir)
    runner = infer_fn or _build_runner(
        package_path, device, imgsz, prefer_ncnn=prefer_ncnn, num_threads=num_threads
    )

    started_trace = not tracemalloc.is_tracing()
    if started_trace:
        tracemalloc.start()
    samples: list[TimeSeriesSample] = []
    crashes = 0
    try:
        for i in range(max(0, warmup_runs)):
            runner(frames[i % len(frames)])

        t_start = time.monotonic()
        deadline = t_start + max(0.0, duration_s)
        req_id = 0
        while True:
            if max_runs is not None and req_id >= max_runs:
                break
            if req_id > 0 and time.monotonic() >= deadline:
                break
            frame = frames[req_id % len(frames)]
            t0 = time.perf_counter()
            try:
                dets = runner(frame)
            except Exception:
                crashes += 1
            else:
                lat_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                tel = read_pi_telemetry()
                samples.append(
                    TimeSeriesSample(
                        elapsed_s=round(time.monotonic() - t_start, 3),
                        req_id=req_id,
                        imgsz=imgsz,
                        latency_ms=lat_ms,
                        queue_wait_ms=0.0,
                        temp_c=tel["temp_c"],
                        cpu_freq_mhz=tel["cpu_freq_mhz"],
                        throttled_hex=tel["throttled_hex"],
                        rss_mb=float(tel["rss_mb"]),
                        concurrency=1,
                        detections=len(dets) if isinstance(dets, list) else 0,
                    )
                )
            req_id += 1
    finally:
        if started_trace:
            tracemalloc.stop()

    if csv_out is not None:
        write_timeseries_csv(samples, csv_out)
    return _summarize_samples(samples, device=device, crashes=crashes), samples


def profile_http_concurrency(
    worker_url: str,
    frames_dir: Path,
    *,
    imgsz: int = EXPORT.imgsz,
    concurrency: int = 3,
    duration_s: float = 60.0,
    max_requests: int | None = None,
    timeout_s: float = 15.0,
    device: str = "pi3b-v1.2-http",
    csv_out: Path | None = None,
    client_factory: Callable[[], Any] | None = None,
) -> tuple[BenchmarkResult, list[TimeSeriesSample]]:
    """Burst concurrent HTTP `/infer` requests against a shared Pi worker to profile queueing & thermal drift."""
    import httpx

    frames = _collect_frames(frames_dir)
    encoded = [base64.b64encode(p.read_bytes()).decode("ascii") for p in frames]
    url = f"{worker_url.rstrip('/')}/infer"
    t_start = time.monotonic()
    deadline = t_start + max(0.0, duration_s)

    lock = threading.Lock()
    samples: list[TimeSeriesSample] = []
    counter = [0]
    crashes = [0]

    def _worker_loop(worker_idx: int) -> None:
        client = client_factory() if client_factory is not None else httpx.Client(timeout=timeout_s)
        try:
            while True:
                with lock:
                    if max_requests is not None and counter[0] >= max_requests:
                        return
                    if counter[0] > 0 and time.monotonic() >= deadline:
                        return
                    req_id = counter[0]
                    counter[0] += 1

                payload = {
                    "frame_id": f"burst-w{worker_idx}-{req_id}",
                    "image_b64": encoded[req_id % len(encoded)],
                    "pose": {"lat": 10.7769, "lon": 106.7009, "altitude_m": 30.0, "heading_deg": 0.0},
                    "image_size": list(UAV.camera_resolution),
                    "imgsz": imgsz,
                }
                t0 = time.perf_counter()
                try:
                    res = client.post(url if client_factory is None else "/infer", json=payload)
                    res.raise_for_status()
                    data = res.json()
                except Exception:
                    with lock:
                        crashes[0] += 1
                    continue

                e2e_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                sample = TimeSeriesSample(
                    elapsed_s=round(time.monotonic() - t_start, 3),
                    req_id=req_id,
                    imgsz=int(data.get("imgsz_used", imgsz)),
                    latency_ms=float(data.get("latency_ms", e2e_ms)),
                    queue_wait_ms=float(data.get("queue_wait_ms", 0.0)),
                    temp_c=data.get("temp_c"),
                    cpu_freq_mhz=data.get("cpu_freq_mhz"),
                    throttled_hex=data.get("throttled_hex"),
                    rss_mb=float(data.get("rss_mb", 0.0) or 0.0),
                    concurrency=concurrency,
                    detections=len(data.get("detections", [])),
                )
                with lock:
                    samples.append(sample)
        finally:
            if client_factory is None:
                close_fn = getattr(client, "close", None)
                if callable(close_fn):
                    close_fn()

    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        futs = [pool.submit(_worker_loop, idx) for idx in range(max(1, concurrency))]
        for f in futs:
            f.result()

    samples.sort(key=lambda s: (s.elapsed_s, s.req_id))
    if csv_out is not None:
        write_timeseries_csv(samples, csv_out)
    return _summarize_samples(samples, device=device, crashes=crashes[0]), samples


def main() -> None:
    p = argparse.ArgumentParser(
        description="Run 1-image spike, benchmark, stability test, or thermal/concurrency CSV profiling."
    )
    p.add_argument("--package", type=Path, default=None, help="Path to exported NCNN directory or .pt weights")
    p.add_argument("--frames", type=Path, default=ROOT / "mock" / "media", help="Directory of test frames")
    p.add_argument("--device", default="pi3b-v1.2-ncnn", help="Device label for benchmark report")
    p.add_argument("--imgsz", type=int, default=EXPORT.imgsz, help="Input image size (e.g. 640 or 320)")
    p.add_argument("--warmup", type=int, default=EXPORT.warmup_runs, help="Warmup iterations")
    p.add_argument("--runs", type=int, default=EXPORT.benchmark_runs, help="Timed benchmark iterations")
    p.add_argument("--stability-s", type=float, default=0.0, help="Optional stability test duration in seconds")
    p.add_argument("--prefer-ncnn", action="store_true", help="Force bare ncnn runtime instead of Ultralytics")
    p.add_argument("--csv-out", type=Path, default=None, help="Write per-request time-series CSV to this path")
    p.add_argument("--duration-s", type=float, default=0.0, help="Sustained profiling duration in seconds")
    p.add_argument("--http-url", default="", help="Profile a running HTTP edge worker (e.g. http://127.0.0.1:7232)")
    p.add_argument("--concurrency", type=int, default=1, help="Concurrent HTTP workers when --http-url is set")
    p.add_argument("--num-threads", type=int, default=None, help="Optional NCNN thread count (e.g. 2 or 4)")
    a = p.parse_args()

    if a.http_url:
        dur = a.duration_s if a.duration_s > 0.0 else 60.0
        res, samples = profile_http_concurrency(
            a.http_url,
            a.frames,
            imgsz=a.imgsz,
            concurrency=a.concurrency,
            duration_s=dur,
            device=f"{a.device}-c{a.concurrency}",
            csv_out=a.csv_out,
        )
        print(f"HTTP concurrency={a.concurrency} imgsz={a.imgsz}: {len(samples)} samples")
        print(format_benchmark_table([res]))
        return

    if a.package is None:
        p.error("--package is required unless --http-url is provided")

    frames = _collect_frames(a.frames)
    runner = _build_runner(a.package, a.device, a.imgsz, prefer_ncnn=a.prefer_ncnn, num_threads=a.num_threads)
    t0 = time.perf_counter()
    first_dets = runner(frames[0])
    spike_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    print(f"1-image check ({frames[0].name}, imgsz={a.imgsz}): {spike_ms} ms, {len(first_dets)} detections")

    if a.csv_out is not None or a.duration_s > 0.0:
        dur = a.duration_s if a.duration_s > 0.0 else 60.0
        res, samples = profile_thermal_burst(
            a.package,
            a.frames,
            imgsz=a.imgsz,
            duration_s=dur,
            warmup_runs=a.warmup,
            device=a.device,
            csv_out=a.csv_out,
            infer_fn=runner,
            prefer_ncnn=a.prefer_ncnn,
        )
        print(f"Profiled {len(samples)} frames over {dur:.0f}s (imgsz={a.imgsz})")
        print(format_benchmark_table([res]))
        return

    cfg = replace(EXPORT, imgsz=a.imgsz, warmup_runs=a.warmup, benchmark_runs=a.runs)
    res = benchmark(a.package, a.frames, device=a.device, cfg=cfg, infer_fn=runner, prefer_ncnn=a.prefer_ncnn)
    print(format_benchmark_table([res]))

    if a.stability_s > 0.0:
        ok = stability_test(
            a.package,
            a.frames,
            cfg=cfg,
            infer_fn=runner,
            duration_s=a.stability_s,
            prefer_ncnn=a.prefer_ncnn,
        )
        temp_after = _read_cpu_temp_c()
        print(f"Stability ({a.stability_s:.0f}s): {'PASS' if ok else 'FAIL'} (temp={temp_after}°C)")


if __name__ == "__main__":
    main()
