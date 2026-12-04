"""Live LAN Hardware-in-the-Loop (HIL) validation against the physical Raspberry Pi 3 Model B V1.2.

Supports balanced pos/neg multi-view site manifests (`--sites-dir`), rotating site slices across
repeats (`--rotate-sites`), time-matched arrival pacing (`--arrival-interval-s`, `--wall-window-s`),
cold-start cooldown (`--start-temp-c`) or heat-soak pre-warming (`--heat-soak-temp-c`), configurable
thread capping (`--cap-threads`, e.g. 2T open-air or 1T sealed-box), mode-order counterbalancing
(`--counterbalance`), incremental checkpointing/resume (`--resume`), exact 95% Student-t confidence
intervals, Holm-Bonferroni corrected paired Wilcoxon tests, and multi-rule confirmation metrics.
"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import math
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
from scipy.stats import t as student_t
from scipy.stats import wilcoxon

from config import EDGE_WORKER, ROOT, THERMAL_EDGE, UAV
from edge.benchmark import _collect_frames
from edge.thermal_model import ThermalParams, validate_against_hil
from edge.worker import AdaptiveEdgePolicy, EdgeWorkerClient


def _is_active_throttled(hex_val: Any) -> bool:
    if hex_val in (None, "", "0x0", "0x00"):
        return False
    try:
        return bool(int(str(hex_val), 16) & 0xF)
    except ValueError:
        return False


def _load_sites_manifest(sites_dir: Path) -> list[dict[str, Any]]:
    manifest = json.loads((sites_dir / "manifest.json").read_text(encoding="utf-8"))
    sites: list[dict[str, Any]] = []
    for entry in manifest["sites"]:
        sdir = sites_dir / entry["site_id"]
        view_paths = [sdir / v for v in entry["views"]]
        sites.append(
            {
                "site_id": entry["site_id"],
                "is_positive": bool(entry["is_positive"]),
                "frame_paths": view_paths,
            }
        )
    return sites


def _slice_sites_for_repeat(
    sites: list[dict[str, Any]] | None,
    *,
    repeat_idx: int,
    n_surveys: int,
    rotate_sites: bool,
) -> list[dict[str, Any]] | None:
    if not sites or not rotate_sites:
        return sites
    total = len(sites)
    start = ((repeat_idx - 1) * n_surveys) % total
    return [sites[(start + i) % total] for i in range(min(n_surveys, total))]


def wait_for_temp_c(worker_url: str, target_temp_c: float, max_wait_s: float = 210.0) -> float | None:
    """Poll `/health` until Pi SoC cools to `target_temp_c` or `max_wait_s` expires."""
    url = f"{worker_url.rstrip('/')}/health"
    t0 = time.monotonic()
    last_t: float | None = None
    with httpx.Client(timeout=3.0, trust_env=False) as hc:
        while True:
            try:
                r = hc.get(url)
                r.raise_for_status()
                last_t = r.json().get("temp_c")
                if last_t is not None and float(last_t) <= target_temp_c:
                    return float(last_t)
            except Exception:
                pass
            if time.monotonic() - t0 >= max_wait_s:
                return float(last_t) if last_t is not None else None
            time.sleep(3.0)


def heat_soak_to_temp_c(
    worker_url: str,
    target_temp_c: float,
    sample_frame: Path,
    *,
    max_wait_s: float = 240.0,
    client_factory: Any | None = None,
) -> float | None:
    """Warm the Pi SoC via continuous 640 px 4T `/infer` calls until `temp_c >= target_temp_c`."""
    img_b64 = base64.b64encode(sample_frame.read_bytes()).decode("ascii")
    payload = {
        "frame_id": "heat-soak",
        "image_b64": img_b64,
        "pose": {"lat": 10.7769, "lon": 106.7009, "altitude_m": 15.0, "heading_deg": 0.0},
        "image_size": list(UAV.camera_resolution),
        "imgsz": 640,
        "num_threads": 4,
        "adaptive": False,
    }
    t0 = time.monotonic()
    last_t: float | None = None
    hc = client_factory() if client_factory is not None else None
    owned_client = (
        httpx.Client(base_url=worker_url.rstrip("/"), timeout=30.0, trust_env=False) if hc is None else None
    )
    active_hc = hc if hc is not None else owned_client
    assert active_hc is not None

    try:
        def _get_temp() -> float | None:
            try:
                r = active_hc.get("/health")
                r.raise_for_status()
                val = r.json().get("temp_c")
                return float(val) if val is not None else None
            except Exception:
                return None

        last_t = _get_temp()
        if last_t is not None and last_t > target_temp_c + 2.0 and hc is None:
            # Cool briefly if previous run finished hotter than the heat-soak band.
            last_t = wait_for_temp_c(worker_url, target_temp_c + 1.5, max_wait_s=min(90.0, max_wait_s))
        if last_t is not None and last_t >= target_temp_c:
            return last_t

        stop_warm = threading.Event()
        temp_lock = threading.Lock()
        latest_t: list[float | None] = [last_t]

        def _warm_worker() -> None:
            while not stop_warm.is_set() and (time.monotonic() - t0 < max_wait_s):
                try:
                    r = active_hc.post("/infer", json=payload)
                    r.raise_for_status()
                    val = r.json().get("temp_c")
                    if val is not None:
                        tf = float(val)
                        with temp_lock:
                            latest_t[0] = tf
                        if tf >= target_temp_c:
                            stop_warm.set()
                            return
                except Exception:
                    time.sleep(0.3)

        n_warm = 1 if hc is not None else 2
        with ThreadPoolExecutor(max_workers=n_warm) as pool:
            futs = [pool.submit(_warm_worker) for _ in range(n_warm)]
            for f in futs:
                f.result()
        return latest_t[0]
    finally:
        if owned_client is not None:
            owned_client.close()


def _effective_views(srows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mirror worker.py: when view k triggers 320->640 escalation, the escalated row replaces it."""
    ordered = sorted(srows, key=lambda r: int(r["req_id"]))
    eff: list[dict[str, Any]] = []
    for fr in ordered:
        is_esc = str(fr.get("escalated", "")).lower() == "true" or fr.get("escalated") is True
        if is_esc and eff:
            eff[-1] = fr
        else:
            eff.append(fr)
    return eff


def _compute_confirmation_rules(
    per_frame_rows: list[dict[str, Any]],
    orbit_rows: list[dict[str, Any]],
) -> dict[str, dict[str, float]]:
    """Compute TP/FP/FN/TN/precision/recall/FPR/F1 for any_2, conf_0.40, and strong_2."""
    gt_by_survey: dict[int, bool] = {}
    for row in orbit_rows:
        gt = row.get("gt_positive")
        if gt in (None, "", "None"):
            continue
        gt_bool = gt if isinstance(gt, bool) else str(gt).lower() == "true"
        gt_by_survey[int(row["survey_idx"])] = gt_bool
    if not gt_by_survey:
        return {}

    by_survey: dict[int, list[dict[str, Any]]] = {}
    for fr in per_frame_rows:
        by_survey.setdefault(int(fr["survey_idx"]), []).append(fr)

    rules = (
        ("any_2", lambda rows: sum(1 for r in _effective_views(rows) if int(r["detections"]) > 0) >= 2),
        ("conf_0.40", lambda rows: sum(1 for r in _effective_views(rows) if float(r["top_conf"]) >= 0.40) >= 2),
        ("strong_2", lambda rows: sum(1 for r in _effective_views(rows) if float(r["top_conf"]) >= 0.55) >= 2),
    )
    out: dict[str, dict[str, float]] = {}
    for rule_name, rule_fn in rules:
        tp = fp = fn = tn = 0
        for s_idx, gt in gt_by_survey.items():
            pred = rule_fn(by_survey.get(s_idx, []))
            if gt and pred:
                tp += 1
            elif (not gt) and pred:
                fp += 1
            elif gt and (not pred):
                fn += 1
            else:
                tn += 1
        prec = round(tp / (tp + fp), 4) if (tp + fp) > 0 else 1.0
        rec = round(tp / (tp + fn), 4) if (tp + fn) > 0 else 1.0
        fpr = round(fp / (fp + tn), 4) if (fp + tn) > 0 else 0.0
        f1 = round(2 * prec * rec / (prec + rec), 4) if (prec + rec) > 0 else 0.0
        out[rule_name] = {
            "tp": float(tp),
            "fp": float(fp),
            "fn": float(fn),
            "tn": float(tn),
            "precision": prec,
            "recall": rec,
            "fpr": fpr,
            "f1": f1,
        }
    return out


def _build_run_summary(
    *,
    mode: str,
    n_surveys: int,
    concurrency: int,
    wall_duration_s: float,
    per_frame_rows: list[dict[str, Any]],
    orbit_rows: list[dict[str, Any]],
    health_rows: list[dict[str, Any]],
    out_csv: Path,
    orbit_csv: Path,
) -> dict[str, Any]:
    frame_temps = [float(r["temp_c"]) for r in per_frame_rows if r.get("temp_c") not in (None, "", "None")]
    health_temps = [float(r["temp_c"]) for r in health_rows if r.get("temp_c") not in (None, "", "None")]
    all_temps = health_temps or frame_temps
    lats = sorted(float(r["latency_ms"]) for r in per_frame_rows)
    qwaits = [float(r["queue_wait_ms"]) for r in per_frame_rows]
    n_frames = len(per_frame_rows)
    f320 = sum(1 for r in per_frame_rows if int(r["imgsz"]) <= 320)
    f320_2t = sum(1 for r in per_frame_rows if int(r["imgsz"]) <= 320 and int(r.get("threads_used", 4)) <= 2)
    f320_1t = sum(1 for r in per_frame_rows if int(r["imgsz"]) <= 320 and int(r.get("threads_used", 4)) == 1)
    f640 = n_frames - f320

    throttled_frames = sum(1 for r in per_frame_rows if _is_active_throttled(r.get("throttled_hex")))
    throttled_health = sum(1 for r in health_rows if _is_active_throttled(r.get("throttled_hex")))
    throttled_pct = (
        round(100.0 * throttled_health / len(health_rows), 2)
        if health_rows
        else round(100.0 * throttled_frames / max(1, n_frames), 2)
    )
    mean_dwell = sum(
        (float(r["total_latency_ms"]) + float(r["total_queue_wait_ms"])) / 1000.0 for r in orbit_rows
    ) / max(1, n_surveys)
    early_hits = sum(
        1
        for r in orbit_rows
        if str(r.get("early_exited", "")).lower() == "true" or r.get("early_exited") is True
    )
    early_pct = 100.0 * early_hits / max(1, n_surveys)
    p95_idx = min(n_frames - 1, int(0.95 * n_frames)) if n_frames else 0

    tp = fp = fn = tn = 0
    for r in orbit_rows:
        gt_raw = r.get("gt_positive")
        if gt_raw in (None, "", "None"):
            continue
        gt = gt_raw if isinstance(gt_raw, bool) else str(gt_raw).lower() == "true"
        pred_raw = r.get("confirmed")
        pred = pred_raw if isinstance(pred_raw, bool) else str(pred_raw).lower() == "true"
        if gt and pred:
            tp += 1
        elif (not gt) and pred:
            fp += 1
        elif gt and (not pred):
            fn += 1
        else:
            tn += 1
    prec = round(tp / (tp + fp), 4) if (tp + fp) > 0 else 1.0
    rec = round(tp / (tp + fn), 4) if (tp + fn) > 0 else 1.0
    f1 = round(2 * prec * rec / (prec + rec), 4) if (prec + rec) > 0 else 0.0
    conf_rules = _compute_confirmation_rules(per_frame_rows, orbit_rows)

    start_temp = health_temps[0] if health_temps else (frame_temps[0] if frame_temps else None)
    end_temp = health_temps[-1] if health_temps else (frame_temps[-1] if frame_temps else None)
    steady_tail = health_temps[-max(1, len(health_temps) // 4) :] if health_temps else frame_temps[-5:]

    return {
        "mode": mode,
        "n_surveys": n_surveys,
        "concurrency": concurrency,
        "wall_duration_s": round(wall_duration_s, 3),
        "total_frames": n_frames,
        "frames_320": f320,
        "frames_320_2t": f320_2t,
        "frames_320_1t": f320_1t,
        "frames_640": f640,
        "mean_latency_ms": round(sum(lats) / max(1, n_frames), 2),
        "p95_latency_ms": round(lats[p95_idx], 2) if lats else 0.0,
        "mean_queue_wait_ms": round(sum(qwaits) / max(1, n_frames), 2),
        "mean_orbit_dwell_s": round(mean_dwell, 3),
        "mean_frames_per_orbit": round(n_frames / max(1, n_surveys), 2),
        "early_exit_rate_pct": round(early_pct, 1),
        "confirmed_orbits": sum(
            1 for r in orbit_rows if str(r.get("confirmed", "")).lower() == "true" or r.get("confirmed") is True
        ),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": prec,
        "recall": rec,
        "f1": f1,
        "confirmation_rules": conf_rules,
        "start_temp_c": start_temp,
        "end_temp_c": end_temp,
        "tail_mean_temp_c": round(sum(steady_tail) / len(steady_tail), 2) if steady_tail else None,
        "peak_temp_c": max(all_temps) if all_temps else None,
        "throttled_frames": throttled_frames,
        "throttled_pct": throttled_pct,
        "csv": str(out_csv),
        "orbits_csv": str(orbit_csv),
    }


def load_run_summary_from_csv(mode: str, out_csv: Path, *, concurrency: int) -> dict[str, Any]:
    """Reconstruct a repeat's summary dictionary from already-completed CSV logs (for `--resume`)."""
    orbit_csv = out_csv.with_name(out_csv.stem + "_orbits.csv")
    health_csv = out_csv.with_name(out_csv.stem + "_health.csv")
    with out_csv.open("r", encoding="utf-8", newline="") as fh:
        per_frame_rows: list[dict[str, Any]] = list(csv.DictReader(fh))
    with orbit_csv.open("r", encoding="utf-8", newline="") as fh:
        orbit_rows: list[dict[str, Any]] = list(csv.DictReader(fh))
    health_rows: list[dict[str, Any]] = []
    if health_csv.is_file():
        with health_csv.open("r", encoding="utf-8", newline="") as fh:
            health_rows = list(csv.DictReader(fh))
    max_t_candidates = [float(r["elapsed_s"]) for r in per_frame_rows if r.get("elapsed_s")] + [
        float(r["elapsed_s"]) for r in health_rows if r.get("elapsed_s")
    ]
    wall_duration_s = max(max_t_candidates) if max_t_candidates else 0.0
    return _build_run_summary(
        mode=mode,
        n_surveys=len(orbit_rows),
        concurrency=concurrency,
        wall_duration_s=wall_duration_s,
        per_frame_rows=per_frame_rows,
        orbit_rows=orbit_rows,
        health_rows=health_rows,
        out_csv=out_csv,
        orbit_csv=orbit_csv,
    )


def run_live_hil_policy(
    worker_url: str,
    frames: list[Path],
    *,
    mode: str,  # "static_640" | "early_exit_640" | "cta_adaptive"
    n_surveys: int = 12,
    concurrency: int = 3,
    out_csv: Path,
    sites: list[dict[str, Any]] | None = None,
    arrival_interval_s: float | None = None,
    wall_window_s: float | None = None,
    cap_threads: int | None = None,
    client_factory: Any | None = None,
) -> dict[str, Any]:
    """Replay `n_surveys` multi-waypoint orbits across `concurrency` drones hitting the shared Pi gateway."""
    t_cfg = replace(THERMAL_EDGE, thermal_cap_threads=cap_threads) if cap_threads is not None else THERMAL_EDGE
    policy = AdaptiveEdgePolicy(t_cfg)
    t_start = time.monotonic()
    lock = threading.Lock()
    per_frame_rows: list[dict[str, Any]] = []
    orbit_rows: list[dict[str, Any]] = []
    health_rows: list[dict[str, Any]] = []
    req_counter = [0]

    use_thermal_gov = mode == "cta_adaptive"
    use_early_exit = mode in ("early_exit_640", "cta_adaptive")
    use_thread_cap = mode == "cta_adaptive"
    fixed_imgsz = None if mode == "cta_adaptive" else 640

    shared_http: httpx.Client | None = (
        httpx.Client(
            base_url=worker_url.rstrip("/"),
            timeout=max(EDGE_WORKER.timeout_s, 30.0),
            trust_env=False,
            limits=httpx.Limits(
                max_connections=max(16, concurrency * 4),
                max_keepalive_connections=max(8, concurrency * 2),
            ),
        )
        if client_factory is None
        else None
    )

    def _run_one_survey(survey_idx: int) -> None:
        if arrival_interval_s is not None and arrival_interval_s > 0.0:
            target_t = t_start + survey_idx * arrival_interval_s
            rem = target_t - time.monotonic()
            if rem > 0.0:
                time.sleep(rem)

        drone_id = f"sim-uav-{(survey_idx % concurrency) + 1}"
        hil = EdgeWorkerClient(
            cfg=EDGE_WORKER if client_factory is not None else type(EDGE_WORKER)(worker_url=worker_url),
            shared_gateway=True,
        )
        http_client = client_factory() if client_factory is not None else shared_http
        if sites:
            site = sites[survey_idx % len(sites)]
            orbit_frames = site["frame_paths"][: policy.cfg.max_survey_frames]
            gt_pos: bool | None = bool(site["is_positive"])
            site_id = str(site["site_id"])
        else:
            orbit_frames = [frames[(survey_idx + k) % len(frames)] for k in range(policy.cfg.max_survey_frames)]
            gt_pos = None
            site_id = f"flat-{survey_idx}"

        res = hil.infer_survey_orbit(
            drone_id,
            orbit_frames,
            (10.7769 + 0.001 * survey_idx, 106.7009 + 0.001 * survey_idx),
            policy=policy,
            use_thermal_gov=use_thermal_gov,
            use_early_exit=use_early_exit,
            use_thread_cap=use_thread_cap,
            fixed_imgsz=fixed_imgsz,
            client=http_client,
        )
        orbit_elapsed_s = round(time.monotonic() - t_start, 3)
        tel = hil.last_telemetry
        with lock:
            for rec in res.frame_records:
                rid = req_counter[0]
                req_counter[0] += 1
                per_frame_rows.append(
                    {
                        "elapsed_s": round(float(rec["t_mono"]) - t_start, 3),
                        "req_id": rid,
                        "survey_idx": survey_idx,
                        "site_id": site_id,
                        "drone_id": drone_id,
                        "mode": mode,
                        "imgsz": int(rec["imgsz"]),
                        "threads_used": int(rec.get("threads_used", 4)),
                        "latency_ms": float(rec["latency_ms"]),
                        "queue_wait_ms": float(rec["queue_wait_ms"]),
                        "queue_depth": int(rec["queue_depth"]),
                        "temp_c": rec["temp_c"],
                        "cpu_freq_mhz": rec["cpu_freq_mhz"],
                        "throttled_hex": rec["throttled_hex"],
                        "rss_mb": rec["rss_mb"],
                        "detections": int(rec["detections"]),
                        "top_conf": float(rec["top_conf"]),
                        "escalated": bool(rec.get("escalated", False)),
                    }
                )
            orbit_rows.append(
                {
                    "elapsed_s": orbit_elapsed_s,
                    "survey_idx": survey_idx,
                    "site_id": site_id,
                    "gt_positive": gt_pos,
                    "drone_id": drone_id,
                    "mode": mode,
                    "frames_used": res.frames_used,
                    "total_latency_ms": res.total_latency_ms,
                    "total_queue_wait_ms": res.total_queue_wait_ms,
                    "peak_temp_c": res.peak_temp_c if res.peak_temp_c is not None else tel.get("temp_c"),
                    "throttled_hex": tel.get("throttled_hex"),
                    "early_exited": res.early_exited,
                    "confirmed": res.confirmed,
                    "imgsz_history": ";".join(str(x) for x in res.imgsz_history),
                }
            )

    stop_poll = threading.Event()

    def _poll_health() -> None:
        if client_factory is not None:
            return
        health_url = f"{worker_url.rstrip('/')}/health"
        with httpx.Client(timeout=3.0, trust_env=False) as hc:
            while not stop_poll.is_set():
                try:
                    r = hc.get(health_url)
                    if r.status_code == 200:
                        d = r.json()
                        health_rows.append(
                            {
                                "elapsed_s": round(time.monotonic() - t_start, 3),
                                "temp_c": d.get("temp_c"),
                                "cpu_freq_mhz": d.get("cpu_freq_mhz"),
                                "throttled_hex": d.get("throttled_hex"),
                                "queue_depth": d.get("queue_depth", 0),
                            }
                        )
                except Exception:
                    pass
                stop_poll.wait(1.0)

    poll_thread = threading.Thread(target=_poll_health, daemon=True)
    poll_thread.start()
    try:
        with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
            futs = [pool.submit(_run_one_survey, idx) for idx in range(n_surveys)]
            for f in futs:
                f.result()

        if wall_window_s is not None and wall_window_s > 0.0:
            rem_window = wall_window_s - (time.monotonic() - t_start)
            if rem_window > 0.0:
                time.sleep(rem_window)
    finally:
        stop_poll.set()
        poll_thread.join(timeout=2.0)
        if shared_http is not None:
            shared_http.close()

    wall_duration_s = round(time.monotonic() - t_start, 3)
    per_frame_rows.sort(key=lambda r: (r["elapsed_s"], r["req_id"]))
    orbit_rows.sort(key=lambda r: (r["elapsed_s"], r["survey_idx"]))
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(per_frame_rows[0].keys()))
        writer.writeheader()
        writer.writerows(per_frame_rows)

    orbit_csv = out_csv.with_name(out_csv.stem + "_orbits.csv")
    with orbit_csv.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(orbit_rows[0].keys()))
        writer.writeheader()
        writer.writerows(orbit_rows)

    if health_rows:
        health_csv = out_csv.with_name(out_csv.stem + "_health.csv")
        with health_csv.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(health_rows[0].keys()))
            writer.writeheader()
            writer.writerows(health_rows)

    return _build_run_summary(
        mode=mode,
        n_surveys=n_surveys,
        concurrency=concurrency,
        wall_duration_s=wall_duration_s,
        per_frame_rows=per_frame_rows,
        orbit_rows=orbit_rows,
        health_rows=health_rows,
        out_csv=out_csv,
        orbit_csv=orbit_csv,
    )


def _ci95_half_width(vals: list[float]) -> float:
    n = len(vals)
    if n < 2:
        return 0.0
    sd = statistics.stdev(vals)
    if not math.isfinite(sd) or sd == 0.0:
        return 0.0
    t_crit = float(student_t.ppf(0.975, df=n - 1))
    return t_crit * sd / math.sqrt(n)


def _paired_wilcoxon_p(a: list[float], b: list[float]) -> float | None:
    if len(a) != len(b) or len(a) < 3:
        return None
    diffs = [x - y for x, y in zip(a, b, strict=True)]
    if all(abs(d) < 1e-9 for d in diffs):
        return 1.0
    try:
        _, pval = wilcoxon(a, b)
        return round(float(pval), 6)
    except Exception:
        return None


def _holm_adjust(pvals: list[float | None]) -> list[float | None]:
    indexed = [(idx, float(p)) for idx, p in enumerate(pvals) if p is not None]
    out: list[float | None] = [None] * len(pvals)
    if not indexed:
        return out
    indexed.sort(key=lambda pair: pair[1])
    m = len(indexed)
    running_max = 0.0
    for rank, (orig_idx, p_raw) in enumerate(indexed):
        adj = min(1.0, (m - rank) * p_raw)
        running_max = max(running_max, adj)
        out[orig_idx] = round(running_max, 6)
    return out


def _aggregate_repeats(runs: list[dict[str, Any]]) -> dict[str, Any]:
    numeric_keys = (
        "wall_duration_s",
        "total_frames",
        "frames_320",
        "frames_320_2t",
        "frames_320_1t",
        "frames_640",
        "mean_latency_ms",
        "p95_latency_ms",
        "mean_queue_wait_ms",
        "mean_orbit_dwell_s",
        "mean_frames_per_orbit",
        "early_exit_rate_pct",
        "tp",
        "fp",
        "fn",
        "tn",
        "precision",
        "recall",
        "f1",
        "start_temp_c",
        "end_temp_c",
        "tail_mean_temp_c",
        "peak_temp_c",
        "throttled_pct",
    )
    out: dict[str, Any] = {"mode": runs[0]["mode"], "repeats": len(runs)}
    for k in numeric_keys:
        vals = [float(r[k]) for r in runs if r.get(k) is not None]
        if not vals:
            continue
        mean_v = statistics.mean(vals)
        std_v = statistics.stdev(vals) if len(vals) > 1 else 0.0
        if not math.isfinite(std_v):
            std_v = 0.0
        out[f"{k}_mean"] = round(mean_v, 3)
        out[f"{k}_std"] = round(std_v, 3)
        out[f"{k}_ci95"] = round(_ci95_half_width(vals), 3)

    rule_agg: dict[str, dict[str, float]] = {}
    for rule_name in ("any_2", "conf_0.40", "strong_2"):
        r_entries = [r["confirmation_rules"][rule_name] for r in runs if rule_name in r.get("confirmation_rules", {})]
        if not r_entries:
            continue
        r_out: dict[str, float] = {}
        for rk in ("tp", "fp", "fn", "tn", "precision", "recall", "fpr", "f1"):
            rvals = [float(e[rk]) for e in r_entries]
            r_out[f"{rk}_mean"] = round(statistics.mean(rvals), 4)
            r_out[f"{rk}_ci95"] = round(_ci95_half_width(rvals), 4)
        rule_agg[rule_name] = r_out
    if rule_agg:
        out["confirmation_rules"] = rule_agg
    return out


def _compute_paired_stats(by_mode: dict[str, list[dict[str, Any]]]) -> dict[str, dict[str, dict[str, float | None]]]:
    """Holm-Bonferroni paired Wilcoxon tests comparing `cta_adaptive` vs `static_640` and `early_exit_640`."""
    ref_runs = by_mode.get("cta_adaptive", [])
    if len(ref_runs) < 3:
        return {}
    metrics = (
        "mean_orbit_dwell_s",
        "mean_queue_wait_ms",
        "peak_temp_c",
        "throttled_pct",
        "mean_latency_ms",
    )
    comparisons = ("static_640", "early_exit_640")
    stats_out: dict[str, dict[str, dict[str, float | None]]] = {}
    for metric in metrics:
        raw_ps: list[float | None] = []
        valid_pairs: list[tuple[str, list[float], list[float]]] = []
        for comp in comparisons:
            comp_runs = by_mode.get(comp, [])
            n_pair = min(len(ref_runs), len(comp_runs))
            pairs = [
                (float(comp_runs[i][metric]), float(ref_runs[i][metric]))
                for i in range(n_pair)
                if comp_runs[i].get(metric) is not None and ref_runs[i].get(metric) is not None
            ]
            xs = [p[0] for p in pairs]
            ys = [p[1] for p in pairs]
            raw_ps.append(_paired_wilcoxon_p(xs, ys))
            valid_pairs.append((comp, xs, ys))
        holm_ps = _holm_adjust(raw_ps)
        metric_map: dict[str, dict[str, float | None]] = {}
        for (comp, xs, ys), p_raw, p_holm in zip(valid_pairs, raw_ps, holm_ps, strict=True):
            mean_diff = round(statistics.mean([y - x for x, y in zip(xs, ys, strict=True)]), 3) if xs else None
            metric_map[f"{comp}_vs_cta_adaptive"] = {
                "n_pairs": float(len(xs)),
                "mean_delta_cta_minus_base": mean_diff,
                "wilcoxon_p": p_raw,
                "wilcoxon_p_holm": p_holm,
            }
        stats_out[metric] = metric_map
    return stats_out


def _write_report(
    out_dir: Path,
    *,
    config_payload: dict[str, Any],
    by_mode: dict[str, list[dict[str, Any]]],
    surrogate_checks: dict[str, list[dict[str, float]]],
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "config": config_payload,
        "runs": by_mode,
        "summary": {m: _aggregate_repeats(runs) for m, runs in by_mode.items() if runs},
        "paired_wilcoxon": _compute_paired_stats(by_mode),
        "surrogate_validation": surrogate_checks,
    }
    (out_dir / "live_hil_summary.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> None:
    p = argparse.ArgumentParser(description="Run live LAN HIL comparison on physical Raspberry Pi 3B V1.2.")
    p.add_argument("--worker-url", required=True, help="Pi worker base URL (e.g. http://192.168.1.50:7232)")
    p.add_argument("--frames", type=Path, default=ROOT / "mock" / "media", help="Directory of aerial test frames")
    p.add_argument("--sites-dir", type=Path, default=None, help="Balanced pos/neg multi-view site directory")
    p.add_argument("--n-surveys", type=int, default=20, help="Number of survey orbits per policy per repeat")
    p.add_argument("--concurrency", type=int, default=3, help="Concurrent drones hitting the shared Pi gateway")
    p.add_argument("--arrival-interval-s", type=float, default=None, help="Inter-orbit arrival spacing (s)")
    p.add_argument("--wall-window-s", type=float, default=None, help="Optional fixed time-matched wall window (s)")
    p.add_argument("--repeats", type=int, default=1, help="Number of repeated runs per policy")
    p.add_argument("--start-temp-c", type=float, default=52.5, help="Cooldown target temperature before each run")
    p.add_argument(
        "--heat-soak-temp-c",
        type=float,
        default=0.0,
        help="If > 0, pre-heat Pi via 640 px 4T frames until SoC reaches this temperature before each run",
    )
    p.add_argument("--cooldown-s", type=float, default=60.0, help="Fallback fixed cooldown when --start-temp-c<=0")
    p.add_argument(
        "--cap-threads",
        type=int,
        default=THERMAL_EDGE.thermal_cap_threads,
        help="Adaptive-GW thermal cap thread count (2 for open-air, 1 for sealed box)",
    )
    p.add_argument(
        "--rotate-sites",
        action="store_true",
        help="Rotate disjoint n_surveys site slices across repeats (paired across modes within each repeat)",
    )
    p.add_argument(
        "--counterbalance",
        action="store_true",
        help="Latin-square rotate policy execution order across repeats to cancel ambient drift",
    )
    p.add_argument(
        "--resume",
        action="store_true",
        help="Reload already-completed repeat CSVs in --out-dir instead of re-running them on the Pi",
    )
    p.add_argument("--thermal-json", type=Path, default=None, help="Optional calibrated ThermalParams for validation")
    p.add_argument("--out-dir", type=Path, default=Path("runs/paper/live_hil"), help="Output directory")
    a = p.parse_args()

    sites = _load_sites_manifest(a.sites_dir) if (a.sites_dir and a.sites_dir.is_dir()) else None
    frames = [] if sites else _collect_frames(a.frames)
    sample_frame = sites[0]["frame_paths"][0] if sites else frames[0]
    a.out_dir.mkdir(parents=True, exist_ok=True)

    base_modes = ("static_640", "early_exit_640", "cta_adaptive")
    by_mode: dict[str, list[dict[str, Any]]] = {m: [] for m in base_modes}
    surrogate_checks: dict[str, list[dict[str, float]]] = {m: [] for m in base_modes}
    params = ThermalParams.from_json(a.thermal_json) if (a.thermal_json and a.thermal_json.is_file()) else None

    config_payload = {
        "sites_dir": str(a.sites_dir) if a.sites_dir else None,
        "total_sites_in_manifest": len(sites) if sites else 0,
        "n_surveys": a.n_surveys,
        "rotate_sites": a.rotate_sites,
        "concurrency": a.concurrency,
        "arrival_interval_s": a.arrival_interval_s,
        "wall_window_s": a.wall_window_s,
        "repeats": a.repeats,
        "start_temp_c": a.start_temp_c,
        "heat_soak_temp_c": a.heat_soak_temp_c,
        "cap_threads": a.cap_threads,
        "counterbalance": a.counterbalance,
    }

    for rep in range(1, max(1, a.repeats) + 1):
        rep_sites = _slice_sites_for_repeat(sites, repeat_idx=rep, n_surveys=a.n_surveys, rotate_sites=a.rotate_sites)
        shift = (rep - 1) % len(base_modes) if a.counterbalance else 0
        ordered_modes = base_modes[shift:] + base_modes[:shift]

        for mode in ordered_modes:
            suffix = "" if a.repeats == 1 else f"_r{rep}"
            out_csv = a.out_dir / f"live_hil_{mode}{suffix}.csv"
            orbit_csv = out_csv.with_name(out_csv.stem + "_orbits.csv")

            if a.resume and out_csv.is_file() and orbit_csv.is_file():
                print(f"[Repeat {rep}/{a.repeats}] Resuming cached {mode} from {out_csv.name}", flush=True)
                res = load_run_summary_from_csv(mode, out_csv, concurrency=a.concurrency)
            else:
                if a.heat_soak_temp_c > 0.0:
                    warmed = heat_soak_to_temp_c(a.worker_url, a.heat_soak_temp_c, sample_frame, max_wait_s=240.0)
                    print(f"[Repeat {rep}/{a.repeats}] Heat-soaked temp for {mode}: {warmed} C", flush=True)
                elif a.start_temp_c > 0.0:
                    cooled = wait_for_temp_c(a.worker_url, a.start_temp_c, max_wait_s=240.0)
                    print(f"[Repeat {rep}/{a.repeats}] Pre-run temp for {mode}: {cooled} C", flush=True)
                elif rep > 1 or mode != ordered_modes[0]:
                    time.sleep(max(0.0, a.cooldown_s))

                print(
                    f"[Repeat {rep}/{a.repeats}] Running Live HIL {mode} "
                    f"({a.n_surveys} orbits, c={a.concurrency}, cap={a.cap_threads}T)...",
                    flush=True,
                )
                res = run_live_hil_policy(
                    a.worker_url,
                    frames,
                    mode=mode,
                    n_surveys=a.n_surveys,
                    concurrency=a.concurrency,
                    out_csv=out_csv,
                    sites=rep_sites,
                    arrival_interval_s=a.arrival_interval_s,
                    wall_window_s=a.wall_window_s,
                    cap_threads=a.cap_threads,
                )

            by_mode[mode].append(res)
            if params is not None:
                surrogate_checks[mode].append(validate_against_hil(params, out_csv))

        # Checkpoint incrementally after every repeat so partial multi-hour campaigns are never lost.
        _write_report(a.out_dir, config_payload=config_payload, by_mode=by_mode, surrogate_checks=surrogate_checks)

    report = _write_report(a.out_dir, config_payload=config_payload, by_mode=by_mode, surrogate_checks=surrogate_checks)
    print(json.dumps({"summary": report["summary"], "paired_wilcoxon": report["paired_wilcoxon"]}, indent=2))


if __name__ == "__main__":
    main()
