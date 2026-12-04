from pathlib import Path

from fastapi.testclient import TestClient

from app.services.paper_eval import PAPER_POLICIES, run_paper_episode, solve_offline_milp
from edge.worker import create_worker_app
from run.live_hil_experiment import (
    _aggregate_repeats,
    _compute_paired_stats,
    _slice_sites_for_repeat,
    heat_soak_to_temp_c,
    load_run_summary_from_csv,
    run_live_hil_policy,
)
from run.paper_experiments import _write_dataclass_csv, summarize_by_workload_and_policy
from run.plot_paper_figures import plot_ablation_and_scaleout, plot_pareto_frontier
from sim.urban_map import generate_urban_arrivals

_MEDIA = Path(__file__).resolve().parents[1] / "mock" / "media"


def test_offline_milp_solves_and_beats_or_matches_online_fifo():
    arrivals = generate_urban_arrivals(workload="osm_clustered_storm", seed=100, n_reports=8, span_s=90.0)
    milp_res = solve_offline_milp(arrivals, n_drones=3, survey_dwell_s=2.0, time_limit_s=5.0)
    assert milp_res.feasible is True
    assert milp_res.mean_wait_s > 0.0
    assert milp_res.lower_bound_mean_wait_s <= milp_res.mean_wait_s + 0.05
    assert milp_res.battery_used_pct > 0.0

    fifo_spec = next(s for s in PAPER_POLICIES if s.policy_id == "FIFO-Idle")
    fifo_ep = run_paper_episode(
        fifo_spec, workload="osm_clustered_storm", seed=100, n_reports=8, span_s=90.0, n_drones=3
    )
    assert milp_res.lower_bound_mean_wait_s <= fifo_ep.mean_wait_s  # type: ignore[union-attr]


def test_paper_episode_cta_vs_insertion640_and_plotting_smoke(tmp_path: Path):
    ins_spec = next(s for s in PAPER_POLICIES if s.policy_id == "Insertion-640")
    ins_gw_spec = next(s for s in PAPER_POLICIES if s.policy_id == "Insertion+EE+GW")
    ssi_gw_spec = next(s for s in PAPER_POLICIES if s.policy_id == "SSI-Auction+EE+GW")
    cta_spec = next(s for s in PAPER_POLICIES if s.policy_id == "CTA-Dispatch")
    zero_spec = next(s for s in PAPER_POLICIES if s.policy_id == "CTA-ZeroBid")
    ab_spec = next(s for s in PAPER_POLICIES if s.policy_id == "CTA-NoEarlyExit")

    eps = []
    for seed in (100, 101):
        for spec in (ins_spec, ins_gw_spec, ssi_gw_spec, cta_spec, zero_spec, ab_spec):
            ep = run_paper_episode(spec, workload="osm_clustered_storm", seed=seed, n_reports=10, span_s=120.0)
            assert ep.tasks_served == ep.tasks_total  # type: ignore[union-attr]
            assert ep.tasks_left == 0  # type: ignore[union-attr]
            eps.append(ep)

    cta_eps = [e for e in eps if e.policy == "CTA-Dispatch"]
    ins_eps = [e for e in eps if e.policy == "Insertion-640"]
    assert sum(e.mean_frames_per_stop for e in cta_eps) < sum(e.mean_frames_per_stop for e in ins_eps)
    assert sum(e.peak_temp_c for e in cta_eps) <= sum(e.peak_temp_c for e in ins_eps) + 0.5

    summary = summarize_by_workload_and_policy(eps)
    sum_csv = _write_dataclass_csv(summary, tmp_path / "summary_table.csv")
    sc_csv = _write_dataclass_csv(eps, tmp_path / "scale_out_results.csv")
    figs_dir = tmp_path / "figures"

    f4 = plot_pareto_frontier(sum_csv, figs_dir)
    f5 = plot_ablation_and_scaleout(sum_csv, sc_csv, figs_dir)
    assert f4 and all(p.is_file() for p in f4)
    assert f5 and all(p.is_file() for p in f5)


def test_live_hil_policy_runner_end_to_end_via_testclient(tmp_path: Path):
    def fake_infer(_frame: Path):
        return [{"cls": "D40", "confidence": 0.88, "box_xyxy": [10.0, 20.0, 80.0, 90.0]}]

    app = create_worker_app(
        infer_fns={320: fake_infer, 640: fake_infer},
        strict_classes=True,
        telemetry_fn=lambda: {"temp_c": 74.0, "cpu_freq_mhz": 1200.0, "throttled_hex": "0x0", "rss_mb": 120.0},
    )
    frames = [_MEDIA / "pothole-1.jpg", _MEDIA / "pothole-2.jpg"]
    with TestClient(app) as client:
        s_static = run_live_hil_policy(
            "http://test-pi",
            frames,
            mode="static_640",
            n_surveys=4,
            concurrency=2,
            out_csv=tmp_path / "static.csv",
            client_factory=lambda: client,
        )
        s_cta = run_live_hil_policy(
            "http://test-pi",
            frames,
            mode="cta_adaptive",
            n_surveys=4,
            concurrency=2,
            out_csv=tmp_path / "cta.csv",
            client_factory=lambda: client,
        )
    assert s_static["mean_frames_per_orbit"] == 8.0
    assert s_cta["mean_frames_per_orbit"] < s_static["mean_frames_per_orbit"]
    assert s_cta["early_exit_rate_pct"] == 100.0


def test_live_hil_stats_cap_threads_rotate_resume_and_heat_soak(tmp_path: Path):
    def fake_infer(_frame: Path):
        return [{"cls": "D40", "confidence": 0.62, "box_xyxy": [10.0, 20.0, 80.0, 90.0]}]

    temp_state = {"t": 68.0}

    def fake_tel():
        temp_state["t"] = min(75.0, temp_state["t"] + 3.5)
        return {"temp_c": temp_state["t"], "cpu_freq_mhz": 1200.0, "throttled_hex": "0x0", "rss_mb": 120.0}

    app = create_worker_app(
        infer_fns={320: fake_infer, 640: fake_infer},
        strict_classes=True,
        telemetry_fn=fake_tel,
    )
    sites = [
        {
            "site_id": f"site_{i:02d}_{'pos' if i % 2 == 0 else 'neg'}",
            "is_positive": i % 2 == 0,
            "frame_paths": [_MEDIA / "pothole-1.jpg"] * 8,
        }
        for i in range(6)
    ]
    sliced_r1 = _slice_sites_for_repeat(sites, repeat_idx=1, n_surveys=2, rotate_sites=True)
    sliced_r2 = _slice_sites_for_repeat(sites, repeat_idx=2, n_surveys=2, rotate_sites=True)
    assert sliced_r1 and sliced_r2
    assert [s["site_id"] for s in sliced_r1] == ["site_00_pos", "site_01_neg"]
    assert [s["site_id"] for s in sliced_r2] == ["site_02_pos", "site_03_neg"]

    with TestClient(app) as client:
        warmed = heat_soak_to_temp_c(
            "http://test-pi", 74.0, _MEDIA / "pothole-1.jpg", max_wait_s=5.0, client_factory=lambda: client
        )
        assert warmed is not None and warmed >= 74.0

        by_mode: dict[str, list[dict]] = {"static_640": [], "early_exit_640": [], "cta_adaptive": []}
        for rep in range(1, 5):
            for mode in ("static_640", "early_exit_640", "cta_adaptive"):
                out_csv = tmp_path / f"live_hil_{mode}_r{rep}.csv"
                res = run_live_hil_policy(
                    "http://test-pi",
                    [],
                    mode=mode,
                    n_surveys=2,
                    concurrency=2,
                    out_csv=out_csv,
                    sites=sliced_r1,
                    cap_threads=1,
                    client_factory=lambda: client,
                )
                by_mode[mode].append(res)

    # Verify resume loader matches freshly computed run summary & confirmation rules.
    reloaded = load_run_summary_from_csv("cta_adaptive", tmp_path / "live_hil_cta_adaptive_r1.csv", concurrency=2)
    assert reloaded["total_frames"] == by_mode["cta_adaptive"][0]["total_frames"]
    assert reloaded["frames_320_1t"] > 0
    assert set(reloaded["confirmation_rules"]) == {"any_2", "conf_0.40", "strong_2"}

    agg = _aggregate_repeats(by_mode["cta_adaptive"])
    assert "mean_orbit_dwell_s_ci95" in agg
    assert "strong_2" in agg["confirmation_rules"]

    stats = _compute_paired_stats(by_mode)
    assert "mean_orbit_dwell_s" in stats
    assert "static_640_vs_cta_adaptive" in stats["mean_orbit_dwell_s"]
    assert stats["mean_orbit_dwell_s"]["static_640_vs_cta_adaptive"]["wilcoxon_p_holm"] is not None
