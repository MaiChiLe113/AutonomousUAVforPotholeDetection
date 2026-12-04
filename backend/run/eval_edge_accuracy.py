"""Evaluate Hai's trained pothole model & exported 320/640 NCNN packages and calibrate VisionCalibration.

Usage (once Hai provides best.pt + frozen YOLO test dataset):
  python -m run.eval_edge_accuracy \
    --weights weights/best.pt \
    --data-yaml data/eval/data.yaml \
    --test-images data/eval/images/test \
    --test-labels data/eval/labels/test \
    --out-dir runs/paper
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

from PIL import Image, ImageEnhance
from scipy.optimize import minimize_scalar
from scipy.stats import multivariate_normal, norm

from config import DATA, EXPORT, INFER, THERMAL_EDGE
from edge.benchmark import _build_runner, _collect_frames
from edge.thermal_model import VisionCalibration
from ml.export import Exporter


def _has_ground_truth_box(image_path: Path, labels_dir: Path | None) -> bool:
    if labels_dir is None:
        return True
    lbl = labels_dir / f"{image_path.stem}.txt"
    if not lbl.is_file():
        return False
    return bool(lbl.read_text(encoding="utf-8").strip())


def _passes_per_class_threshold(det: dict[str, Any], thresholds: dict[str, float], fallback: float) -> bool:
    cls = str(det.get("cls", ""))
    thr = float(thresholds.get(cls, fallback))
    return float(det.get("confidence", 0.0)) >= thr


def _load_image_info(info_csv: Path | None) -> dict[str, dict[str, str]]:
    if info_csv is None or not info_csv.is_file():
        return {}
    out: dict[str, dict[str, str]] = {}
    with info_csv.open(encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            out[row["image"]] = row
    return out


def calibrate_vision_from_frames(
    pkg_320: Path,
    pkg_640: Path,
    images_dir: Path,
    labels_dir: Path | None = None,
    *,
    clean_images_dir: Path | None = None,
    image_info_csv: Path | None = None,
    early_exit_conf: float = THERMAL_EDGE.early_exit_conf,
    conf_thresholds: dict[str, float] | None = None,
    conf_thres: float = 0.25,
    max_images: int | None = None,
    prefer_ncnn: bool = True,
) -> tuple[VisionCalibration, dict[str, Any]]:
    """Measure per-frame TP / strong-hit / FP probabilities at 320 px and 640 px on Hai's aerial test set."""
    frames = _collect_frames(images_dir)
    if max_images is not None:
        frames = frames[:max_images]

    thresholds = dict(conf_thresholds) if conf_thresholds is not None else dict(INFER.conf_thresholds)
    info_map = _load_image_info(image_info_csv)

    r320 = _build_runner(pkg_320, "cpu", 320, prefer_ncnn=prefer_ncnn, conf_thresholds=thresholds)
    r640 = _build_runner(pkg_640, "cpu", 640, prefer_ncnn=prefer_ncnn, conf_thresholds=thresholds)

    def _empty_bucket() -> dict[str, int]:
        return {"pos": 0, "neg": 0, "tp": 0, "tp_strong": 0, "fp": 0, "fp_strong": 0}

    stats: dict[int, dict[str, int]] = {320: _empty_bucket(), 640: _empty_bucket()}
    by_source: dict[str, dict[int, dict[str, int]]] = {}
    agreement = {"both_hit": 0, "only_640_hit": 0, "only_320_hit": 0, "neither_hit": 0}

    for img in frames:
        is_pos = _has_ground_truth_box(img, labels_dir)
        meta = info_map.get(img.name, {})
        src_key = meta.get("source", "unknown")
        neg_tag = meta.get("negative") or meta.get("negative_type")
        if neg_tag:
            src_key = f"{src_key}_{neg_tag}"
        src_bucket = by_source.setdefault(src_key, {320: _empty_bucket(), 640: _empty_bucket()})

        hits: dict[int, bool] = {}
        for res, runner in ((320, r320), (640, r640)):
            dets = [d for d in runner(img) if _passes_per_class_threshold(d, thresholds, conf_thres)]
            top_conf = max((float(d.get("confidence", 0.0)) for d in dets), default=0.0)
            hits[res] = bool(dets)
            for s in (stats[res], src_bucket[res]):
                if is_pos:
                    s["pos"] += 1
                    if dets:
                        s["tp"] += 1
                    if top_conf >= early_exit_conf:
                        s["tp_strong"] += 1
                else:
                    s["neg"] += 1
                    if dets:
                        s["fp"] += 1
                    if top_conf >= early_exit_conf:
                        s["fp_strong"] += 1

        if is_pos:
            if hits[640] and hits[320]:
                agreement["both_hit"] += 1
            elif hits[640] and not hits[320]:
                agreement["only_640_hit"] += 1
            elif hits[320] and not hits[640]:
                agreement["only_320_hit"] += 1
            else:
                agreement["neither_hit"] += 1

    # HighRPD only labels D40 (potholes), so score D40-only false alarms on clean-of-pothole HighRPD tiles.
    clean_stats: dict[int, dict[str, int]] = {
        320: {"neg": 0, "d40_fp": 0, "any_cls_det": 0},
        640: {"neg": 0, "d40_fp": 0, "any_cls_det": 0},
    }
    if clean_images_dir is not None and clean_images_dir.is_dir():
        clean_frames = _collect_frames(clean_images_dir)
        if max_images is not None:
            clean_frames = clean_frames[:max_images]
        for img in clean_frames:
            for res, runner in ((320, r320), (640, r640)):
                dets = [d for d in runner(img) if _passes_per_class_threshold(d, thresholds, conf_thres)]
                clean_stats[res]["neg"] += 1
                if dets:
                    clean_stats[res]["any_cls_det"] += 1
                if any(str(d.get("cls")) == "D40" for d in dets):
                    clean_stats[res]["d40_fp"] += 1

    def _rate(num: int, den: int, fallback: float) -> float:
        return round(num / den, 4) if den > 0 else fallback

    s320, s640 = stats[320], stats[640]
    cal = VisionCalibration(
        tp_detect_320=_rate(s320["tp"], s320["pos"], 0.62),
        tp_strong_320=_rate(s320["tp_strong"], s320["pos"], 0.44),
        tp_detect_640=_rate(s640["tp"], s640["pos"], 0.84),
        tp_strong_640=_rate(s640["tp_strong"], s640["pos"], 0.68),
        fp_rate_320=_rate(s320["fp"], s320["neg"], 0.03),
        fp_rate_640=_rate(s640["fp"], s640["neg"], 0.02),
        fp_strong_320=_rate(s320["fp_strong"], s320["neg"], 0.01),
        fp_strong_640=_rate(s640["fp_strong"], s640["neg"], 0.01),
        true_defect_prevalence=_rate(s640["pos"], s640["pos"] + s640["neg"], 0.80),
        view_correlation=0.75,
        min_confirm_hits=2,
        calibrated=True,
        source_note=(
            f"calibrated on {len(frames)} aerial test images ({s640['pos']} pos, {s640['neg']} all-class neg) "
            f"at early_exit_conf={early_exit_conf} with per-class thresholds {thresholds}"
        ),
    )
    details = {
        "320": s320,
        "640": s640,
        "total_images": len(frames),
        "early_exit_conf": early_exit_conf,
        "conf_thresholds": thresholds,
        "positive_resolution_agreement": agreement,
        "by_source": by_source,
        "clean_highrpd_d40_negatives": clean_stats,
        "aerial_hard_neg_fp_rate_320": _rate(s320["fp"], s320["neg"], 0.0),
        "aerial_hard_neg_fp_rate_640": _rate(s640["fp"], s640["neg"], 0.0),
        "aerial_hard_neg_fp_strong_320": _rate(s320["fp_strong"], s320["neg"], 0.0),
        "aerial_hard_neg_fp_strong_640": _rate(s640["fp_strong"], s640["neg"], 0.0),
        "clean_highrpd_d40_fp_rate_320": _rate(clean_stats[320]["d40_fp"], clean_stats[320]["neg"], 0.0),
        "clean_highrpd_d40_fp_rate_640": _rate(clean_stats[640]["d40_fp"], clean_stats[640]["neg"], 0.0),
    }
    return cal, details


def _fit_probit_rho(binary_matrix: list[list[int]]) -> tuple[float, float, float]:
    """Estimate latent Gaussian-copula probit correlation `rho` from variable- or fixed-length binary views."""
    rows = [r for r in binary_matrix if len(r) >= 2]
    if not rows:
        return 0.75, 0.0, 0.0
    total_hits = sum(sum(row) for row in rows)
    total_obs = sum(len(row) for row in rows)
    p_hat = total_hits / max(1, total_obs)
    if p_hat <= 0.02 or p_hat >= 0.98:
        return 0.75, round(p_hat, 4), 0.0

    # Empirical average pairwise P(y_a = 1, y_b = 1) within each site.
    pair_sum = 0
    pair_cnt = 0
    for row in rows:
        hits = sum(row)
        k_views = len(row)
        pair_sum += hits * (hits - 1)
        pair_cnt += k_views * (k_views - 1)
    p11_emp = pair_sum / max(1, pair_cnt)

    tau = float(norm.ppf(p_hat))

    def _loss(rho: float) -> float:
        p11_mod = float(multivariate_normal.cdf([tau, tau], mean=[0.0, 0.0], cov=[[1.0, rho], [rho, 1.0]]))
        return (p11_mod - p11_emp) ** 2

    opt = minimize_scalar(_loss, bounds=(0.0, 0.98), method="bounded")
    rho_hat = float(opt.x) if math.isfinite(float(opt.x)) else 0.75
    return round(rho_hat, 4), round(p_hat, 4), round(p11_emp, 4)


def estimate_real_sequence_correlation(
    pkg_320: Path,
    pkg_640: Path,
    images_dir: Path,
    labels_dir: Path | None = None,
    *,
    conf_thresholds: dict[str, float] | None = None,
    early_exit_conf: float = THERMAL_EDGE.early_exit_conf,
) -> dict[str, Any]:
    """Measure multi-view correlation strictly across real consecutive UAV video-sequence frames (N6)."""
    frames = _collect_frames(images_dir)

    def _build_seq_clusters(prefix_re: str, max_gap: int) -> list[list[Path]]:
        items: list[tuple[int, Path]] = []
        for p in frames:
            m = re.match(prefix_re, p.name)
            if m:
                items.append((int(m.group(1)), p))
        items.sort(key=lambda x: x[0])
        if not items:
            return []
        clusters: list[list[tuple[int, Path]]] = [[items[0]]]
        for it in items[1:]:
            if it[0] - clusters[-1][-1][0] <= max_gap:
                clusters[-1].append(it)
            else:
                clusters.append([it])
        return [[p for _, p in c] for c in clusters if len(c) >= 2]

    rdv_clusters = _build_seq_clusters(r"rdv_(\d+)_", max_gap=6)
    rdd_clusters = _build_seq_clusters(r"rdd_China_Drone_China_Drone_(\d+)\.", max_gap=4)
    all_clusters = rdv_clusters + rdd_clusters

    thresholds = dict(conf_thresholds) if conf_thresholds is not None else dict(INFER.conf_thresholds)
    r320 = _build_runner(pkg_320, "cpu", 320, prefer_ncnn=True, conf_thresholds=thresholds)
    r640 = _build_runner(pkg_640, "cpu", 640, prefer_ncnn=True, conf_thresholds=thresholds)

    mat_pos_det: dict[int, list[list[int]]] = {320: [], 640: []}
    mat_pos_str: dict[int, list[list[int]]] = {320: [], 640: []}
    mat_neg_det: dict[int, list[list[int]]] = {320: [], 640: []}
    n_pos_clusters = 0
    n_neg_clusters = 0

    for seq in all_clusters:
        pos_views = [p for p in seq if _has_ground_truth_box(p, labels_dir)]
        neg_views = [p for p in seq if not _has_ground_truth_box(p, labels_dir)]
        for sub, is_pos in ((pos_views, True), (neg_views, False)):
            if len(sub) < 2:
                continue
            if is_pos:
                n_pos_clusters += 1
            else:
                n_neg_clusters += 1
            for res, runner in ((320, r320), (640, r640)):
                row_det: list[int] = []
                row_str: list[int] = []
                for p in sub:
                    dets = [d for d in runner(p) if _passes_per_class_threshold(d, thresholds, 0.25)]
                    top_c = max((float(d.get("confidence", 0.0)) for d in dets), default=0.0)
                    row_det.append(1 if dets else 0)
                    row_str.append(1 if top_c >= early_exit_conf else 0)
                if is_pos:
                    mat_pos_det[res].append(row_det)
                    mat_pos_str[res].append(row_str)
                else:
                    mat_neg_det[res].append(row_det)

    rho_640_det, p_640_det, p11_640_det = _fit_probit_rho(mat_pos_det[640])
    rho_640_str, p_640_str, p11_640_str = _fit_probit_rho(mat_pos_str[640])
    rho_320_det, p_320_det, p11_320_det = _fit_probit_rho(mat_pos_det[320])
    rho_320_str, p_320_str, p11_320_str = _fit_probit_rho(mat_pos_str[320])
    rho_640_neg, p_640_neg, p11_640_neg = _fit_probit_rho(mat_neg_det[640])
    rho_320_neg, p_320_neg, p11_320_neg = _fit_probit_rho(mat_neg_det[320])

    # Average across active strong-640 and 320-detect channels (and include pos_640_detect if non-degenerate).
    recommended_rho = round(0.5 * (rho_640_str + rho_320_det), 3)
    return {
        "n_pos_clusters": n_pos_clusters,
        "n_neg_clusters": n_neg_clusters,
        "pos_frames_total": sum(len(r) for r in mat_pos_det[640]),
        "neg_frames_total": sum(len(r) for r in mat_neg_det[640]),
        "pos_640_detect": {"rho": rho_640_det, "p": p_640_det, "p11_emp": p11_640_det},
        "pos_640_strong": {"rho": rho_640_str, "p": p_640_str, "p11_emp": p11_640_str},
        "pos_320_detect": {"rho": rho_320_det, "p": p_320_det, "p11_emp": p11_320_det},
        "pos_320_strong": {"rho": rho_320_str, "p": p_320_str, "p11_emp": p11_320_str},
        "neg_640_fp": {"rho": rho_640_neg, "p": p_640_neg, "p11_emp": p11_640_neg},
        "neg_320_fp": {"rho": rho_320_neg, "p": p_320_neg, "p11_emp": p11_320_neg},
        "recommended_view_correlation": recommended_rho,
    }


def estimate_multiview_correlation(
    pkg_320: Path,
    pkg_640: Path,
    images_dir: Path,
    labels_dir: Path | None = None,
    *,
    conf_thresholds: dict[str, float] | None = None,
    early_exit_conf: float = THERMAL_EDGE.early_exit_conf,
    sample_pos: int = 80,
    sample_neg: int = 40,
) -> dict[str, Any]:
    """Measure empirical multi-view correlation across 8 orbit viewpoints at 320 px and 640 px."""
    frames = _collect_frames(images_dir)
    pos_imgs = [p for p in frames if _has_ground_truth_box(p, labels_dir)]
    neg_imgs = [p for p in frames if not _has_ground_truth_box(p, labels_dir)]

    def _pick(pool: list[Path], k: int) -> list[Path]:
        if len(pool) <= k:
            return pool
        step = len(pool) / k
        return [pool[int(i * step)] for i in range(k)]

    selected_pos = _pick(pos_imgs, sample_pos)
    selected_neg = _pick(neg_imgs, sample_neg)
    thresholds = dict(conf_thresholds) if conf_thresholds is not None else dict(INFER.conf_thresholds)
    r320 = _build_runner(pkg_320, "cpu", 320, prefer_ncnn=True, conf_thresholds=thresholds)
    r640 = _build_runner(pkg_640, "cpu", 640, prefer_ncnn=True, conf_thresholds=thresholds)

    transforms: tuple[tuple[float, float, float], ...] = (
        (-12.0, 0.94, 0.96),
        (-8.0, 0.97, 1.00),
        (-4.0, 1.00, 1.03),
        (0.0, 1.00, 1.00),
        (4.0, 0.96, 0.98),
        (8.0, 0.98, 1.04),
        (12.0, 0.95, 0.97),
        (15.0, 0.93, 1.02),
    )

    mat_pos_det: dict[int, list[list[int]]] = {320: [], 640: []}
    mat_pos_str: dict[int, list[list[int]]] = {320: [], 640: []}
    mat_neg_det: dict[int, list[list[int]]] = {320: [], 640: []}

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_root = Path(tmpdir)
        for group_imgs, is_pos in ((selected_pos, True), (selected_neg, False)):
            for idx, src in enumerate(group_imgs):
                view_paths: list[Path] = []
                with Image.open(src) as raw:
                    rgb = raw.convert("RGB")
                    w, h = rgb.size
                    for k, (ang, crop_f, br) in enumerate(transforms):
                        img = rgb
                        if crop_f < 1.0:
                            cw, ch = max(32, int(round(w * crop_f))), max(32, int(round(h * crop_f)))
                            dx, dy = (w - cw) // 2, (h - ch) // 2
                            img = img.crop((dx, dy, dx + cw, dy + ch)).resize((w, h), Image.Resampling.BILINEAR)
                        if abs(ang) > 1e-3:
                            img = img.rotate(ang, resample=Image.Resampling.BILINEAR, fillcolor=(114, 114, 114))
                        if abs(br - 1.0) > 1e-3:
                            img = ImageEnhance.Brightness(img).enhance(br)
                        vp = tmp_root / f"{'p' if is_pos else 'n'}_{idx}_{k}.jpg"
                        img.save(vp, format="JPEG", quality=90)
                        view_paths.append(vp)

                for res, runner in ((320, r320), (640, r640)):
                    row_det: list[int] = []
                    row_str: list[int] = []
                    for vp in view_paths:
                        dets = [d for d in runner(vp) if _passes_per_class_threshold(d, thresholds, 0.25)]
                        top_c = max((float(d.get("confidence", 0.0)) for d in dets), default=0.0)
                        row_det.append(1 if dets else 0)
                        row_str.append(1 if top_c >= early_exit_conf else 0)
                    if is_pos:
                        mat_pos_det[res].append(row_det)
                        mat_pos_str[res].append(row_str)
                    else:
                        mat_neg_det[res].append(row_det)

    rho_640_det, p_640_det, p11_640_det = _fit_probit_rho(mat_pos_det[640])
    rho_640_str, p_640_str, p11_640_str = _fit_probit_rho(mat_pos_str[640])
    rho_320_det, p_320_det, p11_320_det = _fit_probit_rho(mat_pos_det[320])
    rho_320_str, p_320_str, p11_320_str = _fit_probit_rho(mat_pos_str[320])
    rho_640_neg, p_640_neg, p11_640_neg = _fit_probit_rho(mat_neg_det[640])
    rho_320_neg, p_320_neg, p11_320_neg = _fit_probit_rho(mat_neg_det[320])

    recommended_rho = round(
        0.5 * (rho_640_str + rho_320_det), 3
    )
    return {
        "n_pos_sites": len(selected_pos),
        "n_neg_sites": len(selected_neg),
        "views_per_site": len(transforms),
        "pos_640_detect": {"rho": rho_640_det, "p": p_640_det, "p11_emp": p11_640_det},
        "pos_640_strong": {"rho": rho_640_str, "p": p_640_str, "p11_emp": p11_640_str},
        "pos_320_detect": {"rho": rho_320_det, "p": p_320_det, "p11_emp": p11_320_det},
        "pos_320_strong": {"rho": rho_320_str, "p": p_320_str, "p11_emp": p11_320_str},
        "neg_640_fp": {"rho": rho_640_neg, "p": p_640_neg, "p11_emp": p11_640_neg},
        "neg_320_fp": {"rho": rho_320_neg, "p": p_320_neg, "p11_emp": p11_320_neg},
        "recommended_view_correlation": recommended_rho,
    }


def _val_metrics(model_path: Path, data_yaml: Path, imgsz: int) -> dict[str, Any]:
    from ultralytics import YOLO

    model = YOLO(str(model_path), task="detect") if model_path.is_dir() else YOLO(str(model_path))
    res = model.val(data=str(data_yaml), imgsz=imgsz, batch=1, device="cpu", split="test", verbose=False)
    box = getattr(res, "box", None)
    ap50_arr = getattr(box, "ap50", None)
    ap_arr = getattr(box, "ap", None)
    ap50_by_cls: dict[str, float] = {}
    ap_by_cls: dict[str, float] = {}
    if ap50_arr is not None:
        for idx, cls_name in enumerate(DATA.classes):
            if idx < len(ap50_arr):
                ap50_by_cls[cls_name] = round(float(ap50_arr[idx]), 4)
    if ap_arr is not None:
        for idx, cls_name in enumerate(DATA.classes):
            if idx < len(ap_arr):
                ap_by_cls[cls_name] = round(float(ap_arr[idx]), 4)
    return {
        "mAP50": round(float(getattr(box, "map50", 0.0) or 0.0), 4),
        "mAP50_95": round(float(getattr(box, "map", 0.0) or 0.0), 4),
        "precision": round(float(getattr(box, "mp", 0.0) or 0.0), 4),
        "recall": round(float(getattr(box, "mr", 0.0) or 0.0), 4),
        "AP50": ap50_by_cls,
        "AP50_95": ap_by_cls,
    }


def main() -> None:
    p = argparse.ArgumentParser(description="Evaluate trained pothole weights at 320 & 640 NCNN and save calibration.")
    p.add_argument("--weights", type=Path, required=True, help="Trained FP32 pothole weights (best.pt)")
    p.add_argument("--data-yaml", type=Path, default=None, help="YOLO data.yaml for mAP50 / mAP50-95 evaluation")
    p.add_argument("--test-images", type=Path, required=True, help="Frozen aerial/road test images directory")
    p.add_argument("--test-labels", type=Path, default=None, help="Matching YOLO .txt labels directory")
    p.add_argument("--clean-images", type=Path, default=None, help="Optional clean-road negative images directory")
    p.add_argument("--image-info", type=Path, default=None, help="Optional Hai image_info.csv for source breakdown")
    p.add_argument("--pkg-320", type=Path, default=None, help="Pre-exported 320 px NCNN dir (auto-exported if omitted)")
    p.add_argument("--pkg-640", type=Path, default=None, help="Pre-exported 640 px NCNN dir (auto-exported if omitted)")
    p.add_argument("--max-images", type=int, default=None, help="Optional cap for quick CPU smoke check")
    p.add_argument("--measure-rho", action="store_true", help="Estimate empirical multi-view correlation rho")
    p.add_argument("--out-dir", type=Path, default=Path("runs/paper"), help="Output directory for calibration JSON")
    a = p.parse_args()

    a.out_dir.mkdir(parents=True, exist_ok=True)
    pkg_320 = a.pkg_320
    pkg_640 = a.pkg_640
    if pkg_320 is None:
        pkg_320 = Exporter("pi", replace(EXPORT, imgsz=320))(a.weights, data_yaml=None, model_version="eval-320").path
    if pkg_640 is None:
        pkg_640 = Exporter("pi", replace(EXPORT, imgsz=640))(a.weights, data_yaml=None, model_version="eval-640").path

    summary_path = a.out_dir / "vision_eval_summary.json"
    summary: dict[str, Any] = {}
    if summary_path.is_file() and a.data_yaml is None:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    summary.update({"weights": str(a.weights), "pkg_320": str(pkg_320), "pkg_640": str(pkg_640)})
    if a.data_yaml is not None and a.data_yaml.is_file():
        summary["val_fp32_640"] = _val_metrics(a.weights, a.data_yaml, 640)
        summary["val_ncnn_640"] = _val_metrics(pkg_640, a.data_yaml, 640)
        summary["val_ncnn_320"] = _val_metrics(pkg_320, a.data_yaml, 320)

    cal, frame_counts = calibrate_vision_from_frames(
        pkg_320,
        pkg_640,
        a.test_images,
        a.test_labels,
        clean_images_dir=a.clean_images,
        image_info_csv=a.image_info,
        max_images=a.max_images,
    )
    if a.measure_rho:
        real_rho_info = estimate_real_sequence_correlation(
            pkg_320,
            pkg_640,
            a.test_images,
            a.test_labels,
            conf_thresholds=INFER.conf_thresholds,
        )
        warp_rho_info = estimate_multiview_correlation(
            pkg_320,
            pkg_640,
            a.test_images,
            a.test_labels,
            conf_thresholds=INFER.conf_thresholds,
        )
        real_rho = float(real_rho_info["recommended_view_correlation"])
        warp_rho = float(warp_rho_info["recommended_view_correlation"])
        cal = replace(
            cal,
            view_correlation=real_rho,
            source_note=(
                f"{cal.source_note}; real sequence rho={real_rho}, synthetic warp rho={warp_rho}"
            ),
        )
        summary["real_sequence_correlation"] = real_rho_info
        summary["synthetic_warp_correlation"] = warp_rho_info
        summary["multiview_correlation"] = warp_rho_info

    cal_path = cal.to_json(a.out_dir / "vision_calibration.json")
    summary["frame_counts"] = frame_counts
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print(f"Saved calibrated VisionCalibration -> {cal_path}")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
