from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from edge.benchmark import (
    TimeSeriesSample,
    profile_http_concurrency,
    profile_thermal_burst,
    write_timeseries_csv,
)
from edge.thermal_model import (
    GatewayQueueSimulator,
    ThermalParams,
    VisionCalibration,
    fit_enclosed_summary,
    fit_from_csv,
    validate_against_hil,
)
from edge.worker import AdaptiveEdgePolicy, EdgeWorkerClient, create_worker_app

_MEDIA = Path(__file__).resolve().parents[1] / "mock" / "media"


def test_profile_thermal_burst_and_http_concurrency_with_dual_runners(tmp_path: Path):
    seen_res: list[int] = []

    def fake_320(_frame: Path):
        seen_res.append(320)
        return [{"cls": "D40", "confidence": 0.82, "box_xyxy": [10.0, 10.0, 50.0, 50.0]}]

    def fake_640(_frame: Path):
        seen_res.append(640)
        return [{"cls": "D40", "confidence": 0.91, "box_xyxy": [10.0, 10.0, 50.0, 50.0]}]

    csv_local = tmp_path / "local.csv"
    res_local, samples_local = profile_thermal_burst(
        tmp_path / "dummy",
        _MEDIA,
        imgsz=320,
        duration_s=1.0,
        max_runs=5,
        warmup_runs=1,
        csv_out=csv_local,
        infer_fn=fake_320,
    )
    assert len(samples_local) == 5
    assert res_local.crashes == 0
    assert csv_local.is_file()

    # Worker with dual preloaded runners, strict_classes=True, and hot telemetry (>72 C -> adaptive picks 320).
    hot_tel = {"temp_c": 75.5, "cpu_freq_mhz": 1200.0, "throttled_hex": "0x0", "rss_mb": 140.0}
    app = create_worker_app(
        infer_fns={320: fake_320, 640: fake_640},
        strict_classes=True,
        telemetry_fn=lambda: hot_tel,
    )
    with TestClient(app) as client:
        health = client.get("/health").json()
        assert health["loaded_imgsz"] == [320, 640]
        assert health["temp_c"] == pytest.approx(75.5)

        csv_http = tmp_path / "http.csv"
        res_http, samples_http = profile_http_concurrency(
            "http://test-pi",
            _MEDIA,
            imgsz=640,
            concurrency=2,
            max_requests=6,
            csv_out=csv_http,
            client_factory=lambda: client,
        )
        assert len(samples_http) == 6
        assert res_http.crashes == 0
        assert csv_http.is_file()

        # Adaptive survey orbit under hot temperature steps down to 320 px and early-exits after 2 strong hits.
        hil = EdgeWorkerClient(shared_gateway=True)
        hil.last_telemetry["temp_c"] = 76.0
        orbit = hil.infer_survey_orbit(
            "sim-uav-2",
            [_MEDIA / "pothole-1.jpg"] * 8,
            (10.78, 106.70),
            policy=AdaptiveEdgePolicy(),
            use_thermal_gov=True,
            use_early_exit=True,
            client=client,
        )
        assert orbit.early_exited is True
        assert orbit.frames_used == 2
        assert all(sz == 320 for sz in orbit.imgsz_history)
        assert orbit.confirmed is True


def test_fit_from_csv_and_validate_against_hil_recovers_rc_thermal_params(tmp_path: Path):
    true_p = ThermalParams(
        l_base_320_s=0.40,
        l_base_640_s=1.40,
        t_ambient_c=28.0,
        dt_idle_c=16.0,
        dt_320_c=40.0,
        dt_640_c=58.0,
        tau_th_s=150.0,
        t_throttle_c=80.0,
        throttle_slope_per_c=0.09,
    )

    def _make_csv(name: str, imgsz: int, n_steps: int) -> Path:
        t = 0.0
        temp = true_p.steady_temp_c("idle")
        rows: list[TimeSeriesSample] = []
        for idx in range(n_steps):
            srv = true_p.service_time_s(imgsz, temp)
            temp = true_p.step_temperature(temp, srv, imgsz)
            t += srv
            rows.append(
                TimeSeriesSample(
                    elapsed_s=round(t, 3),
                    req_id=idx,
                    imgsz=imgsz,
                    latency_ms=round(srv * 1000.0, 3),
                    queue_wait_ms=0.0,
                    temp_c=round(temp, 3),
                    cpu_freq_mhz=1200.0 if temp < 80.0 else 900.0,
                    throttled_hex="0x0" if temp < 80.0 else "0x50005",
                    rss_mb=135.0,
                    concurrency=1,
                    detections=1,
                )
            )
        p = tmp_path / name
        write_timeseries_csv(rows, p)
        return p

    csv_640 = _make_csv("stage1_640.csv", 640, 260)
    csv_320 = _make_csv("stage1_320.csv", 320, 260)
    fitted = fit_from_csv([csv_640, csv_320], t_ambient_c=28.0, t_throttle_c=80.0)

    assert fitted.calibrated is True
    assert fitted.l_base_320_s == pytest.approx(0.40, abs=0.03)
    assert fitted.l_base_640_s == pytest.approx(1.40, abs=0.05)
    assert fitted.dt_640_c == pytest.approx(58.0, abs=3.0)
    assert fitted.dt_320_c == pytest.approx(40.0, abs=3.0)
    assert fitted.throttle_slope_per_c > 0.04

    val = validate_against_hil(fitted, csv_640)
    assert val["temp_rmse_c"] < 1.5
    assert val["latency_rmse_ms"] < 80.0


def test_gateway_queue_adaptive_lowers_temp_and_frames_vs_static640():
    params = ThermalParams()
    vis = VisionCalibration()

    gw_static = GatewayQueueSimulator(
        params=params, vision=vis, fixed_imgsz=640, use_thermal_gov=False, use_early_exit=False
    )
    gw_cta = GatewayQueueSimulator(
        params=params, vision=vis, fixed_imgsz=None, use_thermal_gov=True, use_early_exit=True
    )

    for idx in range(15):
        arr_s = idx * 8.0  # heavy overlapping burst
        gw_static.execute_survey(arr_s, task_key=f"burst-{idx}", ground_truth_positive=True)
        gw_cta.execute_survey(arr_s, task_key=f"burst-{idx}", ground_truth_positive=True)

    assert gw_cta.total_frames < gw_static.total_frames
    assert gw_cta.peak_temp_c < gw_static.peak_temp_c
    assert gw_cta.throttled_time_s <= gw_static.throttled_time_s


def test_fit_from_csv_supports_cooldown_trace_and_correlated_multiview_vision(tmp_path: Path):
    true_p = ThermalParams(
        l_base_320_s=0.44,
        l_base_640_s=1.20,
        t_ambient_c=25.0,
        dt_idle_c=22.0,
        dt_320_c=48.0,
        dt_640_c=56.0,
        tau_th_s=140.0,
    )
    cool_rows: list[TimeSeriesSample] = []
    temp = 78.0
    for sec in range(200):
        temp = true_p.step_temperature(temp, 1.0, "idle")
        cool_rows.append(
            TimeSeriesSample(
                elapsed_s=float(sec),
                req_id=sec,
                imgsz=0,
                latency_ms=0.0,
                queue_wait_ms=0.0,
                temp_c=round(temp, 3),
                cpu_freq_mhz=1200.0,
                throttled_hex="0x0",
                rss_mb=30.0,
                concurrency=0,
                detections=0,
            )
        )
    cool_csv = tmp_path / "cooldown.csv"
    write_timeseries_csv(cool_rows, cool_csv)
    fitted = fit_from_csv([cool_csv], t_ambient_c=25.0)
    assert fitted.dt_idle_c == pytest.approx(22.0, abs=1.5)
    assert fitted.tau_th_s == pytest.approx(140.0, abs=10.0)

    # Correlated multi-view probit preserves a real 640 vs 320 recall gap across 8-frame orbits.
    vis = VisionCalibration(
        tp_detect_320=0.55,
        tp_strong_320=0.25,
        tp_detect_640=0.85,
        tp_strong_640=0.60,
        fp_rate_320=0.10,
        fp_rate_640=0.10,
        view_correlation=0.75,
        min_confirm_hits=2,
    )
    gw320 = GatewayQueueSimulator(
        params=true_p, vision=vis, fixed_imgsz=320, use_thermal_gov=False, use_early_exit=False
    )
    gw640 = GatewayQueueSimulator(
        params=true_p, vision=vis, fixed_imgsz=640, use_thermal_gov=False, use_early_exit=False
    )
    hits_320 = sum(
        1 for i in range(60) if gw320.execute_survey(i * 60.0, task_key=f"mv-{i}", ground_truth_positive=True).confirmed
    )
    hits_640 = sum(
        1 for i in range(60) if gw640.execute_survey(i * 60.0, task_key=f"mv-{i}", ground_truth_positive=True).confirmed
    )
    assert hits_640 > hits_320


def test_seed_variant_crn_two_thread_cap_and_reservation_cancellation():
    params = ThermalParams(
        l_base_320_s=0.25,
        l_base_320_2t_s=0.45,
        l_base_640_s=1.00,
        t_ambient_c=25.0,
        dt_idle_c=25.0,
        dt_320_c=57.0,
        dt_320_2t_c=38.0,
        dt_640_c=57.5,
        tau_th_s=47.0,
    )
    gw_a = GatewayQueueSimulator(params=params, seed=101, use_thread_cap=True)
    gw_b = GatewayQueueSimulator(params=params, seed=102, use_thread_cap=True)
    seq_a = [gw_a.execute_survey(i * 500.0, task_key=f"task-{i+1}").frames_used for i in range(12)]
    seq_b = [gw_b.execute_survey(i * 500.0, task_key=f"task-{i+1}").frames_used for i in range(12)]
    assert seq_a != seq_b

    # When starting hot (>= 72 C) under queue pressure, AdaptiveEdgePolicy selects 320 px @ 2 threads.
    hot_pol = AdaptiveEdgePolicy()
    assert hot_pol.choose_threads(temp_c=74.0, use_thermal_gov=True, use_thread_cap=True) == 2
    assert hot_pol.choose_threads(temp_c=68.0, use_thermal_gov=True, use_thread_cap=True) == 4
    assert params.steady_temp_c(320, num_threads=2) < params.steady_temp_c(320, num_threads=4)

    # Cancelling future reservations removes unexecuted intervals after `after_s`.
    gw_c = GatewayQueueSimulator(params=params, seed=101)
    gw_c.execute_survey(200.0, task_key="task-99")
    assert len(gw_c._busy_intervals) > 0
    # Verify O(log K) prefix _temp_at matches sequential integration to < 1e-9.
    for t_probe in (0.0, 199.0, 200.5, 250.0, 400.0):
        seq_temp = params.steady_temp_c("idle")
        t_cur = 0.0
        for s_i, e_i, mode_i, _ in gw_c._busy_intervals:
            if s_i >= t_probe:
                break
            if s_i > t_cur:
                seq_temp = params.step_temperature(seq_temp, s_i - t_cur, "idle")
                t_cur = s_i
            seg_end = min(e_i, t_probe)
            if seg_end > t_cur:
                seq_temp = params.step_temperature(seq_temp, seg_end - t_cur, mode_i)
                t_cur = seg_end
        if t_probe > t_cur:
            seq_temp = params.step_temperature(seq_temp, t_probe - t_cur, "idle")
        assert gw_c._temp_at(t_probe) == pytest.approx(seq_temp, abs=1e-9)

    gw_c.cancel_task_reservations("task-99", after_s=10.0)
    assert gw_c._busy_intervals == []


def test_split_thermal_vs_queue_triggers_and_confirmation_rules():
    hot_pol = AdaptiveEdgePolicy()
    # Thermal off, Queue on -> stays 640 at 76 C when queue_depth=0, steps down to 320 when queue_depth>=1.
    assert hot_pol.choose_imgsz(temp_c=76.0, queue_depth=0, use_thermal_gov=False, use_queue_gov=True) == 640
    assert hot_pol.choose_imgsz(temp_c=55.0, queue_depth=1, use_thermal_gov=False, use_queue_gov=True) == 320
    # Thermal on, Queue off -> steps down at 76 C even with queue_depth=0, stays 640 at 55 C when queue_depth=2.
    assert hot_pol.choose_imgsz(temp_c=55.0, queue_depth=2, use_thermal_gov=True, use_queue_gov=False) == 640
    assert hot_pol.choose_imgsz(temp_c=76.0, queue_depth=0, use_thermal_gov=True, use_queue_gov=False) == 320

    # Stricter strong_2 confirmation reduces hard-negative false alarms cleanly compared to any_2.
    params = ThermalParams()
    vis_any2 = VisionCalibration(fp_rate_640=0.30, fp_strong_640=0.08, view_correlation=0.60, confirm_rule="any_2")
    vis_str2 = VisionCalibration(fp_rate_640=0.30, fp_strong_640=0.08, view_correlation=0.60, confirm_rule="strong_2")
    gw_any2 = GatewayQueueSimulator(params=params, vision=vis_any2, fixed_imgsz=640, use_thermal_gov=False, seed=77)
    gw_str2 = GatewayQueueSimulator(params=params, vision=vis_str2, fixed_imgsz=640, use_thermal_gov=False, seed=77)
    fp_any2 = sum(
        1
        for i in range(40)
        if gw_any2.execute_survey(i * 60.0, task_key=f"neg-{i}", ground_truth_positive=False).confirmed
    )
    fp_str2 = sum(
        1
        for i in range(40)
        if gw_str2.execute_survey(i * 60.0, task_key=f"neg-{i}", ground_truth_positive=False).confirmed
    )
    assert fp_str2 <= fp_any2


def test_fit_enclosed_summary(tmp_path: Path):
    import math

    def _emit(
        name: str,
        *,
        t0: float,
        t_inf: float,
        tau: float,
        dur_s: float,
        step_s: float,
        imgsz: int,
        lat_ms: float,
    ):
        samples: list[TimeSeriesSample] = []
        n = int(dur_s / step_s)
        for i in range(n):
            el = i * step_s
            temp = t_inf + (t0 - t_inf) * math.exp(-el / tau)
            samples.append(
                TimeSeriesSample(
                    elapsed_s=round(el, 3),
                    req_id=i,
                    imgsz=imgsz,
                    latency_ms=lat_ms if imgsz > 0 else 0.0,
                    queue_wait_ms=0.0,
                    temp_c=round(temp, 2),
                    cpu_freq_mhz=1200,
                    throttled_hex="0x20002" if temp >= 80.0 else "0x0",
                    rss_mb=95.0,
                    concurrency=1 if imgsz > 0 else 0,
                    detections=0,
                )
            )
        write_timeseries_csv(samples, tmp_path / name)

    specs = (
        ("pi_stage1_yolo26n_enclosed_idle_init.csv", 52.0, 53.0, 30.0, 0, 0.0),
        ("pi_stage1_yolo26n_enclosed_320_1t.csv", 52.0, 67.0, 300.0, 320, 420.0),
        ("pi_stage1_yolo26n_enclosed_cooldown_1t.csv", 67.0, 53.0, 150.0, 0, 0.0),
        ("pi_stage1_yolo26n_enclosed_320_2t.csv", 55.0, 77.0, 360.0, 320, 270.0),
        ("pi_stage1_yolo26n_enclosed_cooldown_2t.csv", 77.0, 53.0, 180.0, 0, 0.0),
        ("pi_stage1_yolo26n_enclosed_320_4t.csv", 57.0, 85.0, 360.0, 320, 285.0),
        ("pi_stage1_yolo26n_enclosed_cooldown_4t.csv", 85.0, 53.0, 210.0, 0, 0.0),
    )
    for fname, t0, t_inf, dur_s, imgsz, lat_ms in specs:
        _emit(fname, t0=t0, t_inf=t_inf, tau=60.0, dur_s=dur_s, step_s=1.0, imgsz=imgsz, lat_ms=lat_ms)

    summary = fit_enclosed_summary(tmp_path, t_ambient_c=25.0, t_throttle_c=80.0)
    assert summary["dt_320_1t_c"] == pytest.approx(42.0, abs=0.5)
    assert summary["dt_320_2t_c"] == pytest.approx(52.0, abs=0.5)
    assert summary["dt_320_4t_c"] == pytest.approx(60.0, abs=0.5)
    assert summary["dt_idle_c"] == pytest.approx(28.0, abs=0.5)
    assert summary["tau_th_s"] == pytest.approx(60.0, abs=1.0)
    assert summary["max_safe_ambient_1t_c"] > summary["max_safe_ambient_2t_c"]
    assert summary["modes"]["4t"]["throttled_flag_pct"] > 0.0
    assert summary["modes"]["1t"]["throttled_flag_pct"] == 0.0
