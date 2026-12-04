"""Full 30-seed conference paper experiment campaign & statistical summary runner.

Runs:
  1. Main 30-seed comparison across 4 workloads (`light`, `osm_uniform_burst`,
     `osm_clustered_storm`, `osm_tropical_sustained`) with unconfounded `+EE` baselines,
     5 ablations, and Holm-Bonferroni corrected paired Wilcoxon tests.
  2. Scale-out (`N = 3, 5, 10`) on both 25 C storm and 31 C tropical sustained bursts.
  3. Sensitivity & generalization sweeps:
     - `rho_sensitivity.csv` (multi-view correlation sweep)
     - `arrival_rate_sweep.csv` (lambda = 2..12 reports/min)
     - `param_sensitivity.csv` (w_q, w_T, w_s, T_warn, swap_below_pct)
     - `sbc_generalization.csv` (Pi 3B vs enclosed Pi 4B vs enclosed Pi 5 across N=3..15)
     - `downlink_sensitivity.csv` & `fault_resilience.csv` (F1/F2/F3)
  4. Exact proven-optimal Offline MILP benchmark (`milp_optimality_gap.csv`, M=8, N=3).
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import subprocess
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
from scipy.stats import wilcoxon

from app.services.paper_eval import (
    PAPER_POLICIES,
    PaperEpisodeResult,
    run_paper_episode,
    solve_offline_milp,
)
from config import ENERGY, THERMAL_EDGE
from edge.thermal_model import ThermalParams, VisionCalibration, fit_from_csv
from sim.urban_map import generate_urban_arrivals


def _write_dataclass_csv(rows: list[Any], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        return path
    dicts = [asdict(r) if not isinstance(r, dict) else r for r in rows]
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(dicts[0].keys()))
        writer.writeheader()
        writer.writerows(dicts)
    return path


def _mean_ci95(values: list[float], *, decimals: int = 2) -> tuple[float, float]:
    if not values:
        return 0.0, 0.0
    arr = np.asarray(values, dtype=float)
    mean = float(np.mean(arr))
    if len(arr) < 2:
        return round(mean, decimals), 0.0
    se = float(np.std(arr, ddof=1) / math.sqrt(len(arr)))
    return round(mean, decimals), round(1.96 * se, decimals)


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
    """Apply Holm-Bonferroni step-down family-wise error correction."""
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


def summarize_by_workload_and_policy(results: list[PaperEpisodeResult]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str], list[PaperEpisodeResult]] = {}
    for r in results:
        grouped.setdefault((r.workload, r.policy), []).append(r)

    cta_by_ws: dict[tuple[str, int], PaperEpisodeResult] = {
        (r.workload, r.seed): r for r in results if r.policy == "CTA-Dispatch"
    }

    summary_rows: list[dict[str, Any]] = []
    for (workload, policy), items in grouped.items():
        items.sort(key=lambda x: x.seed)
        mw_m, mw_ci = _mean_ci95([x.mean_wait_s for x in items])
        p95_m, p95_ci = _mean_ci95([x.p95_wait_s for x in items])
        bat_m, bat_ci = _mean_ci95([x.battery_used_pct for x in items])
        sw_m, sw_ci = _mean_ci95([float(x.battery_swaps) for x in items])
        temp_m, temp_ci = _mean_ci95([x.peak_temp_c for x in items])
        throt_m, throt_ci = _mean_ci95([x.throttled_pct for x in items])
        f1_m, f1_ci = _mean_ci95([x.confirmation_f1 for x in items], decimals=4)
        rec_m, _ = _mean_ci95([x.recall for x in items], decimals=4)
        fpr_m, _ = _mean_ci95([x.fpr for x in items], decimals=4)
        fr_m, _ = _mean_ci95([x.mean_frames_per_stop for x in items])
        q_m, _ = _mean_ci95([x.mean_queue_wait_s for x in items])
        s320_m, _ = _mean_ci95([x.share_320_pct for x in items])

        p_wait = p_bat = None
        if policy != "CTA-Dispatch":
            matched = [(x, cta_by_ws[(workload, x.seed)]) for x in items if (workload, x.seed) in cta_by_ws]
            if matched:
                p_wait = _paired_wilcoxon_p([a.mean_wait_s for a, _ in matched], [b.mean_wait_s for _, b in matched])
                p_bat = _paired_wilcoxon_p(
                    [a.battery_used_pct for a, _ in matched], [b.battery_used_pct for _, b in matched]
                )

        summary_rows.append(
            {
                "workload": workload,
                "policy": policy,
                "n_seeds": len(items),
                "mean_wait_s": mw_m,
                "mean_wait_ci95": mw_ci,
                "p95_wait_s": p95_m,
                "p95_wait_ci95": p95_ci,
                "battery_pct": bat_m,
                "battery_ci95": bat_ci,
                "swaps_mean": sw_m,
                "swaps_ci95": sw_ci,
                "peak_temp_c": temp_m,
                "peak_temp_ci95": temp_ci,
                "throttled_pct": throt_m,
                "throttled_ci95": throt_ci,
                "mean_queue_wait_s": q_m,
                "mean_frames": fr_m,
                "share_320_pct": s320_m,
                "recall": rec_m,
                "fpr": fpr_m,
                "f1": f1_m,
                "f1_ci95": f1_ci,
                "wilcoxon_p_wait_vs_cta": p_wait,
                "wilcoxon_p_bat_vs_cta": p_bat,
                "wilcoxon_p_wait_holm": None,
                "wilcoxon_p_bat_holm": None,
            }
        )

    # Apply Holm-Bonferroni correction within each workload family.
    by_wl: dict[str, list[int]] = {}
    for idx, row in enumerate(summary_rows):
        by_wl.setdefault(str(row["workload"]), []).append(idx)
    for idxs in by_wl.values():
        adj_w = _holm_adjust([summary_rows[i]["wilcoxon_p_wait_vs_cta"] for i in idxs])
        adj_b = _holm_adjust([summary_rows[i]["wilcoxon_p_bat_vs_cta"] for i in idxs])
        for i, pw, pb in zip(idxs, adj_w, adj_b, strict=True):
            summary_rows[i]["wilcoxon_p_wait_holm"] = pw
            summary_rows[i]["wilcoxon_p_bat_holm"] = pb

    return summary_rows


def format_markdown_summary(rows: list[dict[str, Any]]) -> str:
    header = (
        "| Workload | Policy | Mean Wait (s) | p95 Wait (s) | Battery (%) | Swaps "
        "| Peak Temp (°C) | Throttled (%) | Frames/Stop | 320px (%) | Recall | FPR | F1 | p_Holm(Wait) |\n"
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"
    )
    lines = [header]
    for r in rows:
        ph = r.get("wilcoxon_p_wait_holm")
        p_str = "-" if ph is None else f"{ph:.4g}"
        lines.append(
            f"| {r['workload']} | {r['policy']} "
            f"| {r['mean_wait_s']:.1f} ± {r['mean_wait_ci95']:.1f} "
            f"| {r['p95_wait_s']:.1f} ± {r['p95_wait_ci95']:.1f} "
            f"| {r['battery_pct']:.1f} ± {r['battery_ci95']:.1f} "
            f"| {r['swaps_mean']:.2f} "
            f"| {r['peak_temp_c']:.1f} "
            f"| {r['throttled_pct']:.2f} "
            f"| {r['mean_frames']:.2f} "
            f"| {r['share_320_pct']:.1f} "
            f"| {r['recall']:.3f} "
            f"| {r['fpr']:.3f} "
            f"| {r['f1']:.3f} "
            f"| {p_str} |"
        )
    return "\n".join(lines)


def _run_episode_job(job: dict[str, Any]) -> tuple[str, Any]:
    """Top-level picklable worker wrapper for parallel multi-seed experiment execution."""
    kind = job["kind"]
    if kind == "milp":
        arr = generate_urban_arrivals(
            workload="osm_clustered_storm",
            seed=job["seed"],
            n_reports=job["milp_reports"],
            span_s=90.0,
        )
        dwell_s = round(job["thermal_params"].l_base_320_s * 5.0, 3)
        milp_res = solve_offline_milp(
            arr,
            n_drones=job["n_drones"],
            survey_dwell_s=dwell_s,
            survey_frames=5,
            time_limit_s=job["milp_time_limit"],
        )
        out_row: dict[str, Any] = {
            "seed": job["seed"],
            "n_reports": job["milp_reports"],
            "n_drones": job["n_drones"],
            "milp_feasible": milp_res.feasible,
            "milp_mean_wait_s": milp_res.mean_wait_s,
            "milp_lb_wait_s": milp_res.lower_bound_mean_wait_s,
            "milp_gap_pct": round(
                100.0
                * max(0.0, milp_res.mean_wait_s - milp_res.lower_bound_mean_wait_s)
                / max(1e-6, milp_res.mean_wait_s),
                2,
            ),
            "milp_battery_pct": milp_res.battery_used_pct,
            "milp_solve_s": milp_res.solve_time_s,
        }
        for key_name, pol_spec in job["compare_specs"].items():
            ep = run_paper_episode(
                pol_spec,
                workload="osm_clustered_storm",
                seed=job["seed"],
                n_reports=job["milp_reports"],
                span_s=90.0,
                n_drones=job["n_drones"],
                thermal_params=job["thermal_params"],
                vision_cal=job["vision_cal"],
            )
            out_row[f"{key_name}_mean_wait_s"] = ep.mean_wait_s  # type: ignore[union-attr]
            out_row[f"{key_name}_battery_pct"] = ep.battery_used_pct  # type: ignore[union-attr]
        return "milp", out_row

    out = run_paper_episode(
        job["spec"],
        workload=job["workload"],
        seed=job["seed"],
        n_reports=job["n_reports"],
        span_s=job["span_s"],
        interval_s=job.get("interval_s"),
        n_drones=job.get("n_drones", 3),
        downlink_ms=job.get("downlink_ms"),
        t_ambient_c=job.get("t_ambient_c"),
        thermal_params=job["thermal_params"],
        vision_cal=job["vision_cal"],
        energy_cfg=job.get("energy_cfg"),
        thermal_cfg=job.get("thermal_cfg", THERMAL_EDGE),
        inject_fault=job.get("inject_fault"),
        return_details=job.get("capture", False),
    )
    return kind, (job, out)


def _execute_jobs(jobs: list[dict[str, Any]], workers: int) -> list[tuple[str, Any]]:
    if workers <= 1 or len(jobs) <= 1:
        return [_run_episode_job(j) for j in jobs]
    chunk = 2 if len(jobs) >= workers * 4 else 1
    with ProcessPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(_run_episode_job, jobs, chunksize=chunk))


def main() -> None:
    p = argparse.ArgumentParser(description="Run 30-seed CTA-Dispatch conference paper experiments.")
    p.add_argument("--seeds", type=int, default=30, help="Number of random seeds (100..100+seeds-1)")
    p.add_argument("--sweep-seeds", type=int, default=10, help="Seeds for secondary sweeps (stages 2-5)")
    p.add_argument("--skip-main", action="store_true", help="Skip Stage [1/6] and reuse existing summary_table.md")
    p.add_argument("--n-reports", type=int, default=18, help="Reports per standard burst episode")
    p.add_argument("--span-s", type=float, default=180.0, help="Burst arrival window in simulated seconds")
    p.add_argument("--out-dir", type=Path, default=Path("runs/paper"), help="Output directory for CSV/JSON/MD")
    p.add_argument("--thermal-json", type=Path, default=None, help="Calibrated ThermalParams JSON from physical Pi")
    p.add_argument("--vision-json", type=Path, default=None, help="Calibrated VisionCalibration JSON")
    p.add_argument("--fit-pi-csv", type=Path, nargs="+", default=None, help="Fit ThermalParams from Pi Stage 1 CSV(s)")
    p.add_argument("--ambient-c", type=float, default=25.0, help="Measured ambient temperature (C) during Pi Stage 1")
    p.add_argument("--workers", type=int, default=max(1, min(6, (os.cpu_count() or 2) - 1)), help="Parallel workers")
    p.add_argument("--skip-milp", action="store_true", help="Skip Offline MILP lower-bound solve")
    p.add_argument("--milp-seeds", type=int, default=10, help="Number of seeds for exact MILP gap table")
    p.add_argument("--milp-reports", type=int, default=6, help="Reports per MILP instance (proven optimality)")
    p.add_argument("--milp-time-limit", type=float, default=60.0, help="HiGHS time limit per MILP instance (s)")
    p.add_argument("--only-milp", action="store_true", help="Skip stages [1/6]-[5/6] and run only Stage [6/6] MILP")
    a = p.parse_args()

    a.out_dir.mkdir(parents=True, exist_ok=True)
    if a.fit_pi_csv:
        fitted = fit_from_csv(a.fit_pi_csv, t_ambient_c=a.ambient_c)
        out_p = fitted.to_json(a.out_dir / "thermal_params.json")
        print(f"Fitted physical Pi ThermalParams -> {out_p}")
        if a.seeds <= 0:
            return
        thermal_params = fitted
    elif a.thermal_json and a.thermal_json.is_file():
        thermal_params = ThermalParams.from_json(a.thermal_json)
    else:
        thermal_params = ThermalParams()

    vision_cal = (
        VisionCalibration.from_json(a.vision_json)
        if (a.vision_json and a.vision_json.is_file())
        else VisionCalibration()
    )

    seeds = list(range(100, 100 + a.seeds))
    sweep_seeds = seeds[: min(a.sweep_seeds, len(seeds))]

    # 1. Main comparison across 4 workloads.
    workloads = (
        ("light", 10, 180.0, 240.0, 3, 25.0),
        ("osm_uniform_burst", a.n_reports, a.span_s, None, 3, 25.0),
        ("osm_clustered_storm", a.n_reports, a.span_s, None, 3, 25.0),
        ("osm_tropical_sustained", 48, 240.0, None, 6, 31.0),
    )
    if a.only_milp and (a.out_dir / "summary_table.md").is_file():
        md = (a.out_dir / "summary_table.md").read_text(encoding="utf-8")
    elif a.skip_main and (a.out_dir / "summary_table.md").is_file():
        print("[1/6] Reusing existing Stage [1/6] main_results.csv & summary_table.md (--skip-main).", flush=True)
        md = (a.out_dir / "summary_table.md").read_text(encoding="utf-8")
    else:
        main_jobs: list[dict[str, Any]] = []
        for w_name, n_rep, span_s, iv_s, n_dr, tamb in workloads:
            for spec in PAPER_POLICIES:
                if spec.is_ablation and w_name == "light":
                    continue
                for seed in seeds:
                    capture = (
                        w_name == "osm_tropical_sustained"
                        and seed == seeds[0]
                        and spec.policy_id
                        in (
                            "SSI-Auction+EE",
                            "SSI-Auction+EE+GW",
                            "Insertion-640",
                            "Insertion-640+EE",
                            "Insertion+EE+GW",
                            "CTA-Dispatch",
                        )
                    ) or (w_name == "osm_clustered_storm" and seed == seeds[0] and spec.policy_id == "CTA-Dispatch")
                    main_jobs.append(
                        {
                            "kind": "main",
                            "spec": spec,
                            "workload": w_name,
                            "seed": seed,
                            "n_reports": n_rep,
                            "span_s": span_s,
                            "interval_s": iv_s,
                            "n_drones": n_dr,
                            "t_ambient_c": tamb,
                            "thermal_params": thermal_params,
                            "vision_cal": vision_cal,
                            "capture": capture,
                        }
                    )

        print(f"[1/6] Running {len(main_jobs)} main episodes across {a.workers} worker(s)...", flush=True)
        main_results: list[PaperEpisodeResult] = []
        trace_bundle: dict[str, Any] = {}
        for _, (job, out) in _execute_jobs(main_jobs, a.workers):
            if job["capture"]:
                ep, details = out
                main_results.append(ep)
                key = f"{job['workload']}__{job['spec'].policy_id}"
                trace_bundle[key] = {
                    "episode": asdict(ep),
                    "gateway_trace": [asdict(pt) for pt in details["gateway_trace"]],
                    "mission_routes": details["mission_routes"],
                    "arrivals": details["arrivals"],
                }
            else:
                main_results.append(out)

        _write_dataclass_csv(main_results, a.out_dir / "main_results.csv")
        summary_rows = summarize_by_workload_and_policy(main_results)
        _write_dataclass_csv(summary_rows, a.out_dir / "summary_table.csv")
        md = format_markdown_summary(summary_rows)
        (a.out_dir / "summary_table.md").write_text(md, encoding="utf-8")
        (a.out_dir / "trace_snapshot.json").write_text(json.dumps(trace_bundle, indent=2), encoding="utf-8")

    cta_spec = next(s for s in PAPER_POLICIES if s.policy_id == "CTA-Dispatch")
    cta_zero_spec = next(s for s in PAPER_POLICIES if s.policy_id == "CTA-ZeroBid")
    cta_no_swap_spec = next(s for s in PAPER_POLICIES if s.policy_id == "CTA-NoSwapPricing")
    ins_ee_gw_spec = next(s for s in PAPER_POLICIES if s.policy_id == "Insertion+EE+GW")
    ins_ee_spec = next(s for s in PAPER_POLICIES if s.policy_id == "Insertion-640+EE")
    ins_spec = next(s for s in PAPER_POLICIES if s.policy_id == "Insertion-640")
    ssi_ee_gw_spec = next(s for s in PAPER_POLICIES if s.policy_id == "SSI-Auction+EE+GW")
    ssi_ee_spec = next(s for s in PAPER_POLICIES if s.policy_id == "SSI-Auction+EE")
    ssi_spec = next(s for s in PAPER_POLICIES if s.policy_id == "SSI-Auction")
    fifo_spec = next(s for s in PAPER_POLICIES if s.policy_id == "FIFO-Idle")

    if not a.only_milp:
        # 2. Scale-out (3, 5, 10 drones) across both 25 C storm and 31 C tropical sustained.
        scale_specs = [
            s
            for s in PAPER_POLICIES
            if s.policy_id
            in (
                "SSI-Auction+EE",
                "SSI-Auction+EE+GW",
                "Insertion-640",
                "Insertion-640+EE",
                "Insertion+EE+GW",
                "CTA-Dispatch",
            )
        ]
        scale_jobs = [
            {
                "kind": "scale",
                "spec": spec,
                "workload": wl,
                "seed": seed,
                "n_reports": n_rep,
                "span_s": span_s,
                "n_drones": n_drones,
                "t_ambient_c": tamb,
                "thermal_params": thermal_params,
                "vision_cal": vision_cal,
            }
            for wl, n_rep, span_s, tamb in (
                ("osm_clustered_storm", 24, 180.0, 25.0),
                ("osm_tropical_sustained", 36, 180.0, 31.0),
            )
            for n_drones in (3, 5, 10)
            for spec in scale_specs
            for seed in sweep_seeds
        ]
        print(f"[2/6] Running {len(scale_jobs)} scale-out episodes...", flush=True)
        scale_results = [out for _, (_, out) in _execute_jobs(scale_jobs, a.workers)]
        _write_dataclass_csv(scale_results, a.out_dir / "scale_out_results.csv")

        # 3. Rho sensitivity sweep (M2 + N6: real sequence rho vs synthetic warp rho) + Arrival-rate lambda sweep (M6).
        rho_vals = sorted({0.0, 0.25, 0.50, round(vision_cal.view_correlation, 3), 0.851, 0.90})
        rho_specs = [
            s
            for s in PAPER_POLICIES
            if s.policy_id in ("Insertion-640", "Insertion-320", "SSI-Auction+EE", "Insertion+EE+GW", "CTA-Dispatch")
        ]
        rho_jobs = [
            {
                "kind": "rho",
                "spec": spec,
                "workload": "osm_clustered_storm",
                "seed": seed,
                "n_reports": a.n_reports,
                "span_s": a.span_s,
                "n_drones": 3,
                "t_ambient_c": 25.0,
                "thermal_params": thermal_params,
                "vision_cal": replace(vision_cal, view_correlation=rv),
                "rho": rv,
            }
            for rv in rho_vals
            for spec in rho_specs
            for seed in sweep_seeds
        ]
        print(f"[3a/6] Running {len(rho_jobs)} rho sensitivity episodes...", flush=True)
        rho_rows: list[dict[str, Any]] = []
        for _, (job, ep) in _execute_jobs(rho_jobs, a.workers):
            row = asdict(ep)
            row["rho"] = job["rho"]
            rho_rows.append(row)
        _write_dataclass_csv(rho_rows, a.out_dir / "rho_sensitivity.csv")

        lam_specs = [
            s
            for s in PAPER_POLICIES
            if s.policy_id
            in (
                "SSI-Auction+EE",
                "SSI-Auction+EE+GW",
                "Insertion-640",
                "Insertion-640+EE",
                "Insertion+EE+GW",
                "CTA-Dispatch",
            )
        ]
        lam_jobs = [
            {
                "kind": "lambda",
                "spec": spec,
                "workload": "osm_tropical_sustained",
                "seed": seed,
                "n_reports": n_rep,
                "span_s": 300.0,
                "n_drones": 6,
                "t_ambient_c": 31.0,
                "thermal_params": thermal_params,
                "vision_cal": vision_cal,
                "lambda_rpm": round(n_rep / 5.0, 1),
            }
            for n_rep in (10, 20, 30, 45, 60)
            for spec in lam_specs
            for seed in sweep_seeds
        ]
        print(f"[3b/6] Running {len(lam_jobs)} arrival-rate lambda sweep episodes...", flush=True)
        lam_rows: list[dict[str, Any]] = []
        for _, (job, ep) in _execute_jobs(lam_jobs, a.workers):
            row = asdict(ep)
            row["lambda_rpm"] = job["lambda_rpm"]
            lam_rows.append(row)
        _write_dataclass_csv(lam_rows, a.out_dir / "arrival_rate_sweep.csv")

        # 4. Parameter & swap-threshold sensitivity (M7) + SBC tier generalization (M1).
        param_variants: list[tuple[str, str, Any, Any]] = [
            ("baseline", "default", replace(ENERGY, power_model="multirotor"), THERMAL_EDGE),
            ("w_q", "0.5", replace(ENERGY, power_model="multirotor"), replace(THERMAL_EDGE, queue_stagger_weight=0.5)),
            ("w_q", "2.0", replace(ENERGY, power_model="multirotor"), replace(THERMAL_EDGE, queue_stagger_weight=2.0)),
            (
                "w_T",
                "1.0",
                replace(ENERGY, power_model="multirotor"),
                replace(THERMAL_EDGE, thermal_penalty_s_per_c=1.0),
            ),
            (
                "w_T",
                "4.0",
                replace(ENERGY, power_model="multirotor"),
                replace(THERMAL_EDGE, thermal_penalty_s_per_c=4.0),
            ),
            ("w_s", "0.425", replace(ENERGY, power_model="multirotor"), replace(THERMAL_EDGE, swap_cliff_weight=0.425)),
            ("w_s", "1.70", replace(ENERGY, power_model="multirotor"), replace(THERMAL_EDGE, swap_cliff_weight=1.70)),
            (
                "t_warn_c",
                "68.0",
                replace(ENERGY, power_model="multirotor"),
                replace(THERMAL_EDGE, t_warn_c=68.0, t_thread_cap_c=68.0),
            ),
            (
                "t_warn_c",
                "76.0",
                replace(ENERGY, power_model="multirotor"),
                replace(THERMAL_EDGE, t_warn_c=76.0, t_thread_cap_c=76.0),
            ),
            ("swap_below_pct", "30.0", replace(ENERGY, power_model="multirotor", swap_below_pct=30.0), THERMAL_EDGE),
            ("swap_below_pct", "45.0", replace(ENERGY, power_model="multirotor", swap_below_pct=45.0), THERMAL_EDGE),
            (
                "w_q_w_T_w_s",
                "0.0",
                replace(ENERGY, power_model="multirotor"),
                replace(THERMAL_EDGE, queue_stagger_weight=0.0, thermal_penalty_s_per_c=0.0, swap_cliff_weight=0.0),
            ),
            (
                "zero_all_bid",
                "0.0",
                replace(ENERGY, power_model="multirotor"),
                replace(
                    THERMAL_EDGE,
                    insertion_cost_weight=0.0,
                    virtual_overlap_weight=0.0,
                    queue_stagger_weight=0.0,
                    thermal_penalty_s_per_c=0.0,
                    swap_cliff_weight=0.0,
                ),
            ),
        ]
        param_jobs = [
            {
                "kind": "param",
                "spec": cta_zero_spec if p_name == "zero_all_bid" else cta_spec,
                "workload": "osm_tropical_sustained",
                "seed": seed,
                "n_reports": 36,
                "span_s": 180.0,
                "n_drones": 6,
                "t_ambient_c": 31.0,
                "thermal_params": thermal_params,
                "vision_cal": vision_cal,
                "energy_cfg": ecfg,
                "thermal_cfg": tcfg,
                "param_name": p_name,
                "param_val": p_val,
            }
            for p_name, p_val, ecfg, tcfg in param_variants
            for seed in sweep_seeds
        ]
        param_jobs.extend(
            {
                "kind": "param",
                "spec": cta_no_swap_spec,
                "workload": "osm_tropical_sustained",
                "seed": seed,
                "n_reports": 36,
                "span_s": 180.0,
                "n_drones": 6,
                "t_ambient_c": 31.0,
                "thermal_params": thermal_params,
                "vision_cal": vision_cal,
                "energy_cfg": replace(ENERGY, power_model="multirotor", swap_below_pct=sw_pct),
                "thermal_cfg": THERMAL_EDGE,
                "param_name": "swap_below_pct",
                "param_val": f"{sw_pct:.1f}",
            }
            for sw_pct in (30.0, 45.0, 60.0)
            for seed in sweep_seeds
        )
        print(f"[4a/6] Running {len(param_jobs)} param-sensitivity episodes...", flush=True)
        param_rows = []
        for _, (job, ep) in _execute_jobs(param_jobs, a.workers):
            r = asdict(ep)
            r["param_name"] = job["param_name"]
            r["param_val"] = job["param_val"]
            param_rows.append(r)
        _write_dataclass_csv(param_rows, a.out_dir / "param_sensitivity.csv")

        sbc_profiles: list[tuple[str, ThermalParams]] = [
            ("1.0x (Measured Pi 3B)", thermal_params),
            (
                "2.4x Faster Service",
                replace(
                    thermal_params,
                    l_base_320_s=round(thermal_params.l_base_320_s * 0.42, 4),
                    l_base_320_2t_s=round(thermal_params.l_base_320_2t_s * 0.44, 4),
                    l_base_640_s=round(thermal_params.l_base_640_s * 0.42, 4),
                    dt_idle_c=23.0,
                    dt_320_c=52.0,
                    dt_320_2t_c=44.0,
                    dt_640_c=53.0,
                    tau_th_s=55.0,
                    source_note="scaled 2.4x faster gateway service sensitivity",
                ),
            ),
            (
                "4.5x Faster Service",
                replace(
                    thermal_params,
                    l_base_320_s=round(thermal_params.l_base_320_s * 0.22, 4),
                    l_base_320_2t_s=round(thermal_params.l_base_320_2t_s * 0.24, 4),
                    l_base_640_s=round(thermal_params.l_base_640_s * 0.22, 4),
                    dt_idle_c=22.0,
                    dt_320_c=50.0,
                    dt_320_2t_c=42.0,
                    dt_640_c=51.0,
                    tau_th_s=60.0,
                    source_note="scaled 4.5x faster gateway service sensitivity",
                ),
            ),
        ]
        sbc_jobs = [
            {
                "kind": "sbc",
                "spec": spec,
                "workload": "osm_tropical_sustained",
                "seed": seed,
                "n_reports": 36,
                "span_s": 180.0,
                "n_drones": n_dr,
                "t_ambient_c": 31.0,
                "thermal_params": t_prof,
                "vision_cal": vision_cal,
                "device_tier": dev_name,
            }
            for dev_name, t_prof in sbc_profiles
            for n_dr in (3, 5, 10, 15)
            for spec in (ins_spec, ins_ee_spec, ssi_ee_gw_spec, ins_ee_gw_spec, cta_spec)
            for seed in sweep_seeds
        ]
        print(f"[4b/6] Running {len(sbc_jobs)} faster service-rate sensitivity episodes...", flush=True)
        sbc_rows = []
        for _, (job, ep) in _execute_jobs(sbc_jobs, a.workers):
            r = asdict(ep)
            r["device_tier"] = job["device_tier"]
            sbc_rows.append(r)
        _write_dataclass_csv(sbc_rows, a.out_dir / "sbc_generalization.csv")

        # 4c. Stricter confirmation-rule trade-off (N2: live HIL CSVs + 30-seed tropical simulation).
        conf_rows: list[dict[str, Any]] = []
        live_hil_dir = a.out_dir / "live_hil"
        hil_manifest_p = a.out_dir / "hil_sites_20" / "manifest.json"
        if hil_manifest_p.is_file() and live_hil_dir.is_dir():
            gt_map = {
                s["site_id"]: bool(s["is_positive"])
                for s in json.loads(hil_manifest_p.read_text(encoding="utf-8"))["sites"]
            }
            def _effective_views(srows: list[dict[str, str]]) -> list[dict[str, str]]:
                # Mirror worker.py: when view k triggers 320->640 escalation, the next row replaces it.
                ordered = sorted(srows, key=lambda r: int(r["req_id"]))
                eff: list[dict[str, str]] = []
                for fr in ordered:
                    if str(fr.get("escalated", "")).lower() == "true" and eff:
                        eff[-1] = fr
                    else:
                        eff.append(fr)
                return eff

            hil_rules = (
                (
                    "any_2 (>=2 det)",
                    lambda rows: sum(1 for r in _effective_views(rows) if int(r["detections"]) > 0) >= 2,
                ),
                (
                    "conf_0.40 (>=2 >=0.40)",
                    lambda rows: sum(1 for r in _effective_views(rows) if float(r["top_conf"]) >= 0.40) >= 2,
                ),
                (
                    "strong_2 (>=2 >=0.55)",
                    lambda rows: sum(1 for r in _effective_views(rows) if float(r["top_conf"]) >= 0.55) >= 2,
                ),
            )
            for mode_name in ("static_640", "early_exit_640", "cta_adaptive"):
                for rule_id, rule_fn in hil_rules:
                    tp_l: list[int] = []
                    fp_l: list[int] = []
                    fn_l: list[int] = []
                    tn_l: list[int] = []
                    for rep in (1, 2, 3):
                        csv_p = live_hil_dir / f"live_hil_{mode_name}_r{rep}.csv"
                        if not csv_p.is_file():
                            continue
                        with csv_p.open("r", encoding="utf-8", newline="") as fh:
                            frows = list(csv.DictReader(fh))
                        by_s: dict[int, list[dict[str, str]]] = {}
                        for fr in frows:
                            by_s.setdefault(int(fr["survey_idx"]), []).append(fr)
                        tp = fp = fn = tn = 0
                        for srows in by_s.values():
                            gt = gt_map[srows[0]["site_id"]]
                            pred = rule_fn(srows)
                            if gt and pred:
                                tp += 1
                            elif (not gt) and pred:
                                fp += 1
                            elif gt and (not pred):
                                fn += 1
                            else:
                                tn += 1
                        tp_l.append(tp)
                        fp_l.append(fp)
                        fn_l.append(fn)
                        tn_l.append(tn)
                    if tp_l:
                        tp_m = sum(tp_l) / len(tp_l)
                        fp_m = sum(fp_l) / len(fp_l)
                        fn_m = sum(fn_l) / len(fn_l)
                        tn_m = sum(tn_l) / len(tn_l)
                        rec = tp_m / max(1e-9, tp_m + fn_m)
                        prec = tp_m / max(1e-9, tp_m + fp_m) if (tp_m + fp_m) > 0 else 1.0
                        fpr_v = fp_m / max(1e-9, fp_m + tn_m)
                        f1_v = 2 * prec * rec / max(1e-9, prec + rec) if (prec + rec) > 0 else 0.0
                        conf_rows.append(
                            {
                                "source": f"live_hil_{mode_name}",
                                "rule": rule_id,
                                "tp": round(tp_m, 2),
                                "fp": round(fp_m, 2),
                                "fn": round(fn_m, 2),
                                "precision": round(prec, 4),
                                "recall": round(rec, 4),
                                "fpr": round(fpr_v, 4),
                                "f1": round(f1_v, 4),
                                "mean_wait_s": 0.0,
                            }
                        )
        sim_rule_cfgs = (
            ("any_2 (>=2 det)", replace(vision_cal, confirm_rule="any_2"), THERMAL_EDGE),
            ("strong_2 (>=2 >=0.55)", replace(vision_cal, confirm_rule="strong_2"), THERMAL_EDGE),
            (
                "any_3 (>=3 det, ee=3)",
                replace(vision_cal, confirm_rule="any_3"),
                replace(THERMAL_EDGE, early_exit_min_hits=3),
            ),
        )
        for rname, rvis, rtcfg in sim_rule_cfgs:
            sim_rule_jobs = [
                {
                    "kind": "conf_rule",
                    "spec": cta_spec,
                    "workload": "osm_tropical_sustained",
                    "seed": s,
                    "n_reports": 48,
                    "span_s": 240.0,
                    "n_drones": 6,
                    "t_ambient_c": 31.0,
                    "thermal_params": thermal_params,
                    "vision_cal": rvis,
                    "thermal_cfg": rtcfg,
                }
                for s in seeds
            ]
            rule_eps = [ep for _, (_, ep) in _execute_jobs(sim_rule_jobs, a.workers)]
            conf_rows.append(
                {
                    "source": "sim_tropical_cta_30seed",
                    "rule": rname,
                    "tp": 0.0,
                    "fp": 0.0,
                    "fn": 0.0,
                    "precision": round(sum(e.precision for e in rule_eps) / len(rule_eps), 4),
                    "recall": round(sum(e.recall for e in rule_eps) / len(rule_eps), 4),
                    "fpr": round(sum(e.fpr for e in rule_eps) / len(rule_eps), 4),
                    "f1": round(sum(e.confirmation_f1 for e in rule_eps) / len(rule_eps), 4),
                    "mean_wait_s": round(sum(e.mean_wait_s for e in rule_eps) / len(rule_eps), 2),
                }
            )
        _write_dataclass_csv(conf_rows, a.out_dir / "confirmation_rules.csv")

        # 5. Downlink sensitivity + Fault resilience (F1/F2/F3).
        sens_jobs = [
            {
                "kind": "sens",
                "spec": spec,
                "workload": "osm_clustered_storm",
                "seed": seed,
                "n_reports": a.n_reports,
                "span_s": a.span_s,
                "downlink_ms": dl_ms,
                "thermal_params": thermal_params,
                "vision_cal": vision_cal,
            }
            for dl_ms in (20.0, 40.0, 100.0)
            for spec in (ins_spec, cta_spec)
            for seed in sweep_seeds
        ]
        fault_jobs = [
            {
                "kind": "fault",
                "spec": spec,
                "workload": "osm_clustered_storm",
                "seed": seed,
                "n_reports": a.n_reports,
                "span_s": a.span_s,
                "thermal_params": thermal_params,
                "vision_cal": vision_cal,
                "inject_fault": fault,
            }
            for fault in ("s7_recall", "s8_edge_fail", "s10_offline")
            for spec in (ssi_ee_spec, ins_spec, cta_spec)
            for seed in sweep_seeds
        ]
        print(f"[5/6] Running {len(sens_jobs) + len(fault_jobs)} downlink & fault episodes...", flush=True)
        sens_results = [out for _, (_, out) in _execute_jobs(sens_jobs, a.workers)]
        _write_dataclass_csv(sens_results, a.out_dir / "downlink_sensitivity.csv")

        fault_rows: list[dict[str, Any]] = []
        for _, (job, ep) in _execute_jobs(fault_jobs, a.workers):
            row = asdict(ep)
            row["fault"] = job["inject_fault"]
            fault_rows.append(row)
        _write_dataclass_csv(fault_rows, a.out_dir / "fault_resilience.csv")

    # 6. Proven-optimal Offline MILP benchmark (M=6, N=2).
    if not a.skip_milp:
        milp_jobs = [
            {
                "kind": "milp",
                "seed": seed,
                "milp_reports": a.milp_reports,
                "n_drones": 2,
                "milp_time_limit": a.milp_time_limit,
                "thermal_params": thermal_params,
                "vision_cal": vision_cal,
                "compare_specs": {
                    "fifo": fifo_spec,
                    "ssi": ssi_spec,
                    "ssi_ee": ssi_ee_spec,
                    "ssi_ee_gw": ssi_ee_gw_spec,
                    "ins": ins_spec,
                    "ins_ee": ins_ee_spec,
                    "ins_ee_gw": ins_ee_gw_spec,
                    "cta_zero": cta_zero_spec,
                    "cta": cta_spec,
                },
            }
            for seed in seeds[: min(a.milp_seeds, len(seeds))]
        ]
        print(
            f"[6/6] Solving {len(milp_jobs)} proven-optimal Offline MILP instances (M={a.milp_reports}, N=2)...",
            flush=True,
        )
        milp_rows = [res for _, res in _execute_jobs(milp_jobs, a.workers)]
        _write_dataclass_csv(milp_rows, a.out_dir / "milp_optimality_gap.csv")

    git_commit = os.getenv("GIT_COMMIT", "unknown")
    git_branch = os.getenv("GIT_BRANCH", "unknown")
    try:
        git_commit = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], text=True, stderr=subprocess.DEVNULL
        ).strip()
        git_branch = subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], text=True, stderr=subprocess.DEVNULL
        ).strip()
    except Exception:
        pass
    meta = {
        "generated_at_utc": datetime.now(tz=UTC).isoformat(),
        "git_branch": git_branch,
        "git_commit": git_commit,
        "thermal_calibrated": thermal_params.calibrated,
        "thermal_source": thermal_params.source_note,
        "vision_calibrated": vision_cal.calibrated,
        "vision_source": vision_cal.source_note,
        "seeds": seeds,
    }
    (a.out_dir / "experiment_metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    print("\n=== Paper Experiment Summary ===")
    print(f"Thermal calibrated: {thermal_params.calibrated} ({thermal_params.source_note})")
    print(f"Vision calibrated:  {vision_cal.calibrated} ({vision_cal.source_note})\n")
    print(md)


if __name__ == "__main__":
    main()
