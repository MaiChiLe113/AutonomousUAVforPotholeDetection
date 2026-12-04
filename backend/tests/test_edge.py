import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.models import (
    FLYING_STATES,
    AppMeta,
    Detection,
    FlightPlan,
    Mission,
    MissionState,
    PlanStatus,
    Report,
    ReportStatus,
)
from app.routers.common import complete_mission
from app.services.allocators import run_scenario
from app.services.dispatcher import (
    TaskStatus,
    advance_mission,
    dispatch_tick,
    enqueue_report,
    get_edge_forecast,
    get_edge_orbit,
    get_task,
    mission_flight_estimate,
)
from app.services.fleet import get_mission_start
from config import EDGE_WORKER, EXPORT, FLEET, THERMAL_EDGE
from edge.benchmark import (
    _decode_rgb_frame,
    _parse_yolov8_ncnn_output,
    benchmark,
    format_benchmark_table,
    stability_test,
)
from edge.worker import EdgeWorkerClient, _normalize_cls, create_worker_app
from ml.export import Exporter
from sim.energy import estimate

_MEDIA = Path(__file__).resolve().parents[1] / "mock" / "media"


class _FakeYolo:
    def __init__(self, weights: Path, val_map: float = 0.745) -> None:
        self.weights = weights
        self.val_map = val_map
        self.export_calls: list[dict] = []

    def export(self, **kwargs):
        self.export_calls.append(kwargs)
        fmt = kwargs["format"]
        if fmt == "ncnn":
            return self.weights.with_name(f"{self.weights.stem}_ncnn_model")
        return self.weights.with_suffix(".engine")

    def val(self, **kwargs):
        del kwargs
        return {"metrics/mAP50-95(B)": self.val_map}


def test_exporter_pi_and_jetson_packages_and_accuracy_check(tmp_path: Path):
    weights = tmp_path / "best.pt"
    weights.write_bytes(b"weights")
    data_yaml = tmp_path / "data.yaml"
    data_yaml.write_text("path: .\n")

    models: dict[Path, _FakeYolo] = {}

    def loader(path: Path) -> _FakeYolo:
        if path not in models:
            models[path] = _FakeYolo(path, val_map=0.745)
        return models[path]

    pi_exp = Exporter("pi", model_loader=loader)
    pi_no_calib = pi_exp(weights, data_yaml=None, model_version="v1")
    assert pi_no_calib.target == "pi"
    assert pi_no_calib.path.name == "best_ncnn_model"
    assert pi_no_calib.settings["format"] == "ncnn"
    assert pi_no_calib.settings["int8"] is False
    assert pi_no_calib.settings["deployment"] == "pi-ncnn"

    pi_with_calib = pi_exp(weights, data_yaml=data_yaml, model_version="v1")
    assert pi_with_calib.settings["int8"] is True
    assert pi_with_calib.settings["deployment"] == "pi-int8"
    assert pi_exp.check_accuracy(pi_with_calib, fp32_map=0.750, data_yaml=data_yaml) is True
    assert pi_exp.check_accuracy(pi_with_calib, fp32_map=0.800, data_yaml=data_yaml) is False

    jetson_exp = Exporter("jetson", model_loader=loader)
    jetson_pkg = jetson_exp(weights, data_yaml=data_yaml, model_version="v1")
    assert jetson_pkg.path.name == "best.engine"
    assert jetson_pkg.settings["deployment"] == "jetson-int8"


def test_benchmark_and_stability_test_on_seed_frames(tmp_path: Path):
    cfg = replace(EXPORT, warmup_runs=2, benchmark_runs=20)
    calls = 0

    def fake_infer(frame: Path):
        nonlocal calls
        calls += 1
        assert frame.is_file()
        return [{"cls": "D40"}]

    result = benchmark(tmp_path / "yolov8n_ncnn_model", _MEDIA, device="pi3b+-ncnn", cfg=cfg, infer_fn=fake_infer)
    assert calls == 22
    assert result.device == "pi3b+-ncnn"
    assert result.median_latency_ms >= 0.0
    assert result.p95_latency_ms >= result.median_latency_ms
    assert result.crashes == 0
    assert "pi3b+-ncnn" in format_benchmark_table([result])

    assert (
        stability_test(tmp_path / "yolov8n_ncnn_model", _MEDIA, cfg=cfg, infer_fn=fake_infer, duration_s=0.02)
        is True
    )

    def crashing_infer(_frame: Path):
        raise RuntimeError("boom")

    assert (
        stability_test(tmp_path / "yolov8n_ncnn_model", _MEDIA, cfg=cfg, infer_fn=crashing_infer, duration_s=0.02)
        is False
    )


def test_edge_worker_hil_mission_and_logged_fallback_when_pi_unreachable(caplog, tmp_path: Path):
    from datetime import UTC, datetime

    def fake_pi_infer(_frame: Path):
        return [
            {
                "cls": "D40",
                "confidence": 0.91,
                "box_xyxy": [100.0, 200.0, 320.0, 410.0],
            }
        ]

    app = create_worker_app(infer_fn=fake_pi_infer, deployment="pi-ncnn", model_version="v0.1")
    hil = EdgeWorkerClient(cfg=replace(EDGE_WORKER, worker_url="http://pi.local:7232"))

    with TestClient(app) as client:
        assert client.get("/health").json()["deployment"] == "pi-ncnn"
        dets, lat_ms = hil.infer_mission(
            "sim-uav-1",
            [{"id": 1, "cls": "D40"}],
            (10.7800, 106.7030),
            frame_path=_MEDIA / "pothole-1.jpg",
            client=client,
        )
    assert len(dets) == 1
    assert dets[0]["deployment"] == "pi-ncnn"
    assert dets[0]["cls"] == "D40"
    assert lat_ms == hil.measured_latency_ms
    assert hil.survey_dwell_s() == round(lat_ms / 1000.0, 3)

    # Persist detections from the Pi worker onto a simulated Mission and verify DB state.
    engine = create_engine(f"sqlite:///{tmp_path / 'hil_test.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    local = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with local() as db:
        r = Report(lat=10.7800, lon=106.7030, photo_path="seed/pothole-1.jpg", status=ReportStatus.uav_dispatched)
        db.add(r)
        db.flush()
        fp = FlightPlan(
            report_id=r.id,
            drone_id="sim-uav-1",
            altitude_m=30.0,
            survey_radius_m=25.0,
            route=[{"lat": FLEET.base_lat, "lon": FLEET.base_lon, "alt": 30.0, "action": "takeoff"}],
            status=PlanStatus.approved,
        )
        db.add(fp)
        db.flush()
        m = Mission(flight_plan_id=fp.id, report_id=r.id, state=MissionState.surveying)
        db.add(m)
        db.commit()
        db.refresh(m)

        assert complete_mission(db, m, datetime(2026, 11, 16, 10, 5, tzinfo=UTC), dets) is True
        db.refresh(r)
        assert r.status == ReportStatus.confirmed
        stored_dets = list(db.scalars(select(Detection).where(Detection.mission_id == m.id)).all())
        assert len(stored_dets) == 1
        assert stored_dets[0].deployment == "pi-ncnn"
        assert stored_dets[0].cls == "D40"

    # Shared ground-station gateway: drone 2's frames go to the same Pi worker.
    with TestClient(app) as client:
        d2_dets, d2_lat = hil.infer_mission(
            "sim-uav-2",
            [{"id": 1, "cls": "D40"}],
            (10.7800, 106.7030),
            frame_path=_MEDIA / "pothole-1.jpg",
            client=client,
        )
    assert d2_dets and d2_dets[0]["deployment"] == "pi-ncnn"
    assert d2_lat == hil.measured_latency_ms

    # Legacy single-drone mode: other drones use mock edge with delay sampled from the Pi's measured latency.
    legacy = EdgeWorkerClient(cfg=replace(EDGE_WORKER, worker_url="http://pi.local:7232", shared_gateway=False))
    d2_dets, d2_lat = legacy.infer_mission("sim-uav-2", [{"id": 1, "cls": "D40"}], (10.7800, 106.7030))
    assert isinstance(d2_dets, list)
    assert abs(d2_lat - legacy.measured_latency_ms) <= EDGE_WORKER.latency_jitter_ms + 0.01

    # Unreachable Pi worker for drone 1 logs a warning (never silent) and falls back to mock edge.
    class _BrokenClient:
        def post(self, *_args, **_kwargs):
            raise RuntimeError("connection timed out")

    with caplog.at_level(logging.WARNING):
        fb_dets, _ = hil.infer_mission(
            "sim-uav-1",
            [{"id": 1, "cls": "D40"}],
            (10.7800, 106.7030),
            client=_BrokenClient(),
        )
    assert isinstance(fb_dets, list)
    assert any("falling back to mock edge" in rec.message for rec in caplog.records)


def test_ncnn_frame_decode_parser_and_cls_normalization():
    np = pytest.importorskip("numpy")
    pytest.importorskip("PIL")

    rgb_bytes, w, h = _decode_rgb_frame(_MEDIA / "pothole-1.jpg")
    assert w > 0 and h > 0
    assert len(rgb_bytes) == w * h * 3

    # Build a synthetic (1, 8, 4) YOLOv8 output: 4 boxes + 4 classes (D00, D10, D20, D40) at imgsz=320.
    raw = np.zeros((1, 8, 4), dtype=np.float32)
    # Anchor 0 & 1 overlap heavily (same class D40 -> NMS keeps higher score 0.90)
    raw[0, :4, 0] = [160.0, 160.0, 64.0, 64.0]
    raw[0, 7, 0] = 0.90
    raw[0, :4, 1] = [162.0, 162.0, 64.0, 64.0]
    raw[0, 7, 1] = 0.70
    # Anchor 2: non-overlapping D10
    raw[0, :4, 2] = [64.0, 64.0, 32.0, 32.0]
    raw[0, 5, 2] = 0.80
    # Anchor 3: below threshold 0.25 -> filtered out
    raw[0, :4, 3] = [240.0, 240.0, 20.0, 20.0]
    raw[0, 4, 3] = 0.15

    dets = _parse_yolov8_ncnn_output(
        raw, orig_w=640, orig_h=480, imgsz=320, names={0: "D00", 1: "D10", 2: "D20", 3: "D40"}
    )
    assert len(dets) == 2
    assert dets[0]["cls"] == "D40"
    assert dets[0]["confidence"] == pytest.approx(0.90)
    assert dets[0]["box_xyxy"] == pytest.approx([256.0, 192.0, 384.0, 288.0])
    assert dets[1]["cls"] == "D10"

    assert _normalize_cls("D20") == "D20"
    assert _normalize_cls("car") == "D40"


def test_yolo26_end2end_ncnn_parser_per_class_thresholds_and_letterbox():
    np = pytest.importorskip("numpy")

    # End-to-end (1, 4, 6) [x1, y1, x2, y2, conf, cls_id] at imgsz=640 with 640x480 letterbox (gain=1.0, pad_y=80).
    raw_e2e = np.array(
        [
            [
                [100.0, 180.0, 220.0, 280.0, 0.270, 3.0],  # D40 >= 0.267 -> kept
                [50.0, 100.0, 120.0, 160.0, 0.250, 2.0],   # D20 < 0.287 -> filtered out
                [300.0, 200.0, 400.0, 300.0, 0.240, 0.0],  # D00 >= 0.232 -> kept
                [0.0, 0.0, 0.0, 0.0, 0.050, 1.0],          # below all thresholds
            ]
        ],
        dtype=np.float32,
    )
    names = {0: "D00", 1: "D10", 2: "D20", 3: "D40"}
    thrs = {"D00": 0.232, "D10": 0.233, "D20": 0.287, "D40": 0.267}
    dets = _parse_yolov8_ncnn_output(
        raw_e2e,
        orig_w=640,
        orig_h=480,
        imgsz=640,
        names=names,
        conf_thresholds=thrs,
        end2end=True,
        gain=1.0,
        pad_x=0.0,
        pad_y=80.0,
    )
    assert [d["cls"] for d in dets] == ["D40", "D00"]
    assert dets[0]["box_xyxy"] == pytest.approx([100.0, 100.0, 220.0, 200.0])
    assert dets[1]["box_xyxy"] == pytest.approx([300.0, 120.0, 400.0, 220.0])


_PI_HEALTH = {"status": "ok", "temp_c": 60.0, "queue_depth": 0}


def _run_hil_mission(monkeypatch, tmp_path: Path, infer_fn, *, post=None, health: dict | None = _PI_HEALTH) -> dict:
    """Enqueue one report, fly it to completion through dispatch_tick against a fake Pi worker, return results."""
    worker_app = create_worker_app(infer_fn=infer_fn, deployment="pi-ncnn", model_version="yolov8n-stock-0.1")
    monkeypatch.setenv("PI_WORKER_URL", "http://pi-test.local:7232")
    monkeypatch.setattr("app.services.dispatcher._read_pi_health", lambda _url: health)

    with TestClient(worker_app) as worker_client:

        class _Resp:
            def __init__(self, inner) -> None:
                self._inner = inner

            def raise_for_status(self) -> None:
                if self._inner.status_code >= 400:
                    raise RuntimeError(f"HTTP {self._inner.status_code}")

            def json(self) -> dict:
                return self._inner.json()

        monkeypatch.setattr(
            "edge.worker.httpx.post",
            post or (lambda _url, json=None, timeout=None: _Resp(worker_client.post("/infer", json=json))),
        )

        engine = create_engine(f"sqlite:///{tmp_path / 'hil_dispatch.db'}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        local = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
        with local() as db:
            t0 = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
            report = Report(
                lat=10.7800,
                lon=106.7030,
                photo_path="seed/pothole-1.jpg",
                status=ReportStatus.under_review,
                created_at=t0,
                updated_at=t0,
            )
            db.add(report)
            db.commit()
            db.refresh(report)

            task = enqueue_report(db, report, now=t0)
            mission = db.get(Mission, task.mission_id)
            assert mission is not None
            m_start = get_mission_start(db, mission)
            forecast = get_edge_forecast(db, mission.id)
            # Duration from the same estimate the dispatcher uses, including the launch forecast.
            est = estimate(
                mission.flight_plan.route,
                start_battery_pct=m_start.battery_pct,
                start_pos=m_start.pos,
                extra_survey_dwell_s=m_start.extra_survey_dwell_s,
                max_survey_waypoints_per_stop=m_start.survey_frames,
            )
            dispatch_tick(db, now=t0 + timedelta(seconds=est.duration_s + 1.0))
            db.refresh(mission)
            db.refresh(report)
            return {
                "m_start": m_start,
                "forecast": forecast,
                "drone_id": task.drone_id,
                "mission_state": mission.state,
                "report_status": report.status,
                "task_status": get_task(db, task.task_id).status,  # type: ignore[union-attr]
                "stored": list(db.scalars(select(Detection).where(Detection.mission_id == mission.id)).all()),
                "orbit": get_edge_orbit(db, mission.id),
            }


def test_dispatch_tick_runs_survey_orbit_with_early_exit_on_shared_gateway(monkeypatch, tmp_path: Path):
    seen_frames: list[tuple[str, int]] = []

    def fake_pi_infer(frame: Path):
        seen_frames.append((frame.name, len(frame.read_bytes())))
        return [{"cls": "car", "confidence": 0.88, "box_xyxy": [10.0, 20.0, 110.0, 140.0]}]

    res = _run_hil_mission(monkeypatch, tmp_path, fake_pi_infer)
    assert res["drone_id"] == "sim-uav-1"
    assert res["mission_state"] == MissionState.done
    assert res["report_status"] == ReportStatus.confirmed
    assert res["task_status"] == TaskStatus.completed
    # Two strong hits (conf >= early_exit_conf) end the orbit on the GCS before all waypoints are sent.
    assert len(seen_frames) == THERMAL_EDGE.early_exit_min_hits < THERMAL_EDGE.max_survey_frames
    assert seen_frames[0][1] > 1000
    orbit = res["orbit"]
    assert orbit["source"] == "report_photo"
    assert orbit["early_exited"] is True and orbit["confirmed"] is True and orbit["fallback"] is False
    assert orbit["frames_used"] == THERMAL_EDGE.early_exit_min_hits
    assert len(res["stored"]) == THERMAL_EDGE.early_exit_min_hits
    assert {d.deployment for d in res["stored"]} == {"pi-ncnn"}
    assert {d.model_version for d in res["stored"]} == {"yolov8n-stock-0.1"}
    assert {d.cls for d in res["stored"]} == {"D40"}


def test_survey_orbit_uses_recorded_site_views_and_rejects_clean_site(monkeypatch, tmp_path: Path):
    site_dir = tmp_path / "sites" / "site_00_neg"
    site_dir.mkdir(parents=True)
    views = [f"view_{k}.jpg" for k in range(THERMAL_EDGE.max_survey_frames)]
    for v in views:
        (site_dir / v).write_bytes(b"NEG-" + v.encode())
    manifest = {"sites": [{"site_id": "site_00_neg", "is_positive": False, "views": views}]}
    (tmp_path / "sites" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("HIL_ORBIT_SITES_DIR", str(tmp_path / "sites"))

    seen: list[bytes] = []

    def fake_pi_infer(frame: Path):
        seen.append(frame.read_bytes())
        return []

    res = _run_hil_mission(monkeypatch, tmp_path, fake_pi_infer)
    # No detections: every waypoint view is sent, no early exit, report not confirmed.
    assert seen == [b"NEG-" + v.encode() for v in views]
    assert res["report_status"] == ReportStatus.not_confirmed
    assert res["stored"] == []
    assert res["orbit"]["source"] == "site:site_00_neg"
    assert res["orbit"]["early_exited"] is False and res["orbit"]["confirmed"] is False
    assert res["orbit"]["frames_used"] == THERMAL_EDGE.max_survey_frames


def test_survey_orbit_falls_back_to_mock_edge_when_gateway_fails(monkeypatch, tmp_path: Path, caplog):
    def broken_post(_url, json=None, timeout=None):
        raise RuntimeError("connection refused")

    with caplog.at_level(logging.WARNING):
        res = _run_hil_mission(monkeypatch, tmp_path, lambda _f: [], post=broken_post)
    assert res["mission_state"] == MissionState.done
    assert res["orbit"]["fallback"] is True
    assert all(d.deployment != "pi-ncnn" for d in res["stored"])
    assert any("falling back to mock edge" in rec.message for rec in caplog.records)


def test_offline_scenario_never_calls_configured_pi(monkeypatch):
    calls: list[str] = []
    monkeypatch.setenv("PI_WORKER_URL", "http://pi-test.local:7232")

    def recording_post(url, json=None, timeout=None):
        calls.append(url)
        raise RuntimeError("offline scenarios must not reach the Pi")

    monkeypatch.setattr("edge.worker.httpx.post", recording_post)
    monkeypatch.setattr("app.services.dispatcher._read_pi_health", lambda url: calls.append(url))
    run_scenario(scenario="burst", allocator="baseline", seed=42, n_reports=3)
    assert calls == []


def test_live_launch_forecast_sets_duration_and_battery(monkeypatch, tmp_path: Path):
    res = _run_hil_mission(
        monkeypatch,
        tmp_path,
        lambda _f: [{"cls": "D40", "confidence": 0.9, "box_xyxy": [1.0, 1.0, 9.0, 9.0]}],
        health={"status": "ok", "temp_c": 74.0, "queue_depth": 0},
    )
    fc, m_start = res["forecast"], res["m_start"]
    assert fc is not None and fc["telemetry"] == "live" and fc["pi_temp_c"] == 74.0
    assert len(fc["stops"]) == 1 and fc["extra_survey_dwell_s"] > 0.0
    # The forecast is what the mission's duration and battery are computed from.
    assert m_start.extra_survey_dwell_s == fc["extra_survey_dwell_s"]
    assert m_start.survey_frames == fc["survey_frames"]
    assert 1 <= fc["survey_frames"] <= THERMAL_EDGE.max_survey_frames
    assert res["mission_state"] == MissionState.done
    assert res["orbit"]["forecast_dwell_s"] == fc["extra_survey_dwell_s"]
    assert res["orbit"]["measured_pi_s"] >= 0.0


def test_live_launch_forecast_from_idle_pi_when_health_unavailable(monkeypatch, tmp_path: Path):
    res = _run_hil_mission(monkeypatch, tmp_path, lambda _f: [], health=None)
    fc = res["forecast"]
    assert fc is not None and fc["telemetry"] == "unavailable" and fc["pi_temp_c"] is None
    assert res["m_start"].extra_survey_dwell_s == fc["extra_survey_dwell_s"] > 0.0


def _due_hil_mission(monkeypatch, tmp_path: Path, worker_client: TestClient, on_infer=None):
    """A sessionmaker and a launched mission against a fake Pi, plus a time after its launch-fixed flight ends."""
    import threading

    lock = threading.Lock()

    class _Resp:
        def __init__(self, data: dict) -> None:
            self._data = data

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return self._data

    def post(_url, json=None, timeout=None):
        if on_infer is not None:
            on_infer()
        with lock:  # the in-process worker app is called one request at a time; the GCS side stays concurrent
            return _Resp(worker_client.post("/infer", json=json).json())

    monkeypatch.setenv("PI_WORKER_URL", "http://pi-test.local:7232")
    monkeypatch.setattr("app.services.dispatcher._read_pi_health", lambda _url: _PI_HEALTH)
    monkeypatch.setattr("edge.worker.httpx.post", post)
    engine = create_engine(f"sqlite:///{tmp_path / 'claim.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    local = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with local() as db:
        t0 = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
        report = Report(
            lat=10.7800,
            lon=106.7030,
            photo_path="seed/pothole-1.jpg",
            status=ReportStatus.under_review,
            created_at=t0,
            updated_at=t0,
        )
        db.add(report)
        db.commit()
        task = enqueue_report(db, report, now=t0)
        mission = db.get(Mission, task.mission_id)
        assert mission is not None and mission.state in (MissionState.takeoff, MissionState.surveying)
        t_done = t0 + timedelta(seconds=mission_flight_estimate(db, mission).duration_s + 1.0)
        return local, mission.id, task.task_id, t_done


def test_concurrent_reads_run_one_pi_orbit_per_mission(monkeypatch, tmp_path: Path):
    """Polls that land together on a finished mission send its survey orbit to the Pi once, not once each."""
    import threading
    import time

    frames_seen: list[str] = []

    def fake_pi_infer(frame: Path):
        frames_seen.append(frame.name)
        return [{"cls": "D40", "confidence": 0.9, "box_xyxy": [1.0, 1.0, 9.0, 9.0]}]

    worker_app = create_worker_app(infer_fn=fake_pi_infer, deployment="pi-ncnn", model_version="yolov8n-stock-0.1")
    with TestClient(worker_app) as worker_client:
        local, mission_id, task_id, t_done = _due_hil_mission(
            monkeypatch, tmp_path, worker_client, on_infer=lambda: time.sleep(0.3)  # a slow Pi keeps the race open
        )
        n_polls = 4
        barrier = threading.Barrier(n_polls)
        errors: list[BaseException] = []

        def poll() -> None:
            try:
                with local() as db:
                    mission = db.get(Mission, mission_id)
                    barrier.wait()
                    advance_mission(db, mission, t_done)
            except BaseException as exc:  # surfaced below; a thread's exception is otherwise lost
                errors.append(exc)

        threads = [threading.Thread(target=poll) for _ in range(n_polls)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not errors, errors

        # One orbit: it exits early after early_exit_min_hits strong hits, so a duplicate orbit would double this.
        assert len(frames_seen) == THERMAL_EDGE.early_exit_min_hits
        with local() as db:
            mission = db.get(Mission, mission_id)
            assert mission.state == MissionState.done
            dispatch_tick(db, now=t_done)  # closes the task of a mission a read finished
            assert get_task(db, task_id).status == TaskStatus.completed  # type: ignore[union-attr]
            stored = db.scalars(select(Detection).where(Detection.mission_id == mission_id)).all()
            assert len(stored) == THERMAL_EDGE.early_exit_min_hits


def test_held_orbit_claim_blocks_other_reads_and_stale_claim_is_taken_over(monkeypatch, tmp_path: Path):
    frames_seen: list[str] = []

    def fake_pi_infer(frame: Path):
        frames_seen.append(frame.name)
        return []

    worker_app = create_worker_app(infer_fn=fake_pi_infer, deployment="pi-ncnn", model_version="yolov8n-stock-0.1")
    with TestClient(worker_app) as worker_client:
        local, mission_id, task_id, t_done = _due_hil_mission(monkeypatch, tmp_path, worker_client)
        key = f"dispatcher:edge_claim:{mission_id}"
        with local() as db:
            # Another request is mid-orbit: reads and the tick leave the mission flying and do not call the Pi.
            db.add(AppMeta(key=key, value=datetime.now(UTC).isoformat()))
            db.commit()
            mission = db.get(Mission, mission_id)
            advance_mission(db, mission, t_done)
            dispatch_tick(db, now=t_done)  # must stop, not spin on the held mission
            assert mission.state in FLYING_STATES and frames_seen == []
            assert get_task(db, task_id).status == TaskStatus.dispatched  # type: ignore[union-attr]

            # That request crashed: once its claim is older than the timeout, the next read runs the orbit.
            old = datetime.now(UTC) - timedelta(seconds=EDGE_WORKER.orbit_claim_timeout_s + 1.0)
            db.get(AppMeta, key).value = old.isoformat()  # type: ignore[union-attr]
            db.commit()
            advance_mission(db, mission, t_done)
            assert mission.state == MissionState.done
            assert len(frames_seen) == THERMAL_EDGE.max_survey_frames  # clean site: no early exit
            dispatch_tick(db, now=t_done)
            assert get_task(db, task_id).status == TaskStatus.completed  # type: ignore[union-attr]
