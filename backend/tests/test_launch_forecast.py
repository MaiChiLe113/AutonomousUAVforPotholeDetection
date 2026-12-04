"""Launch forecast on every live launch path: manual launch, splice, recall (docs/fleet-plan.md section 5)."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

import app.services.dispatcher as dispatcher
from app.db import Base, SessionLocal
from app.main import create_app
from app.models import Mission, MissionState, Report, ReportStatus
from app.services.dispatcher import (
    enqueue_report,
    get_edge_forecast,
    mission_flight_estimate,
    recall_mission,
)
from app.services.fleet import MissionStart, get_mission_start, record_mission_start, set_drone_offline
from sim.energy import estimate

MONITOR_HEADERS = {"X-Role": "monitor"}  # control endpoints need the monitor role


@pytest.fixture
def live_pi(monkeypatch):
    monkeypatch.setenv("PI_WORKER_URL", "http://pi-test.local:7232")
    monkeypatch.setattr(dispatcher, "_read_pi_health", lambda _url: {"temp_c": 60.0, "queue_depth": 0})


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'forecast.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)() as session:
        yield session


def _report(db: Session, lat: float, lon: float, t: datetime) -> Report:
    report = Report(
        lat=lat,
        lon=lon,
        photo_path="seed/pothole-1.jpg",
        status=ReportStatus.under_review,
        created_at=t,
        updated_at=t,
    )
    db.add(report)
    db.commit()
    db.refresh(report)
    return report


def test_manual_launch_gets_forecast_and_flies_the_forecast_duration(live_pi):
    with TestClient(create_app(), headers=MONITOR_HEADERS) as client:
        assert client.post("/dev/reset").status_code == 200
        plan = client.post("/reports/1/flight-plan").json()
        mission_id = client.post(f"/flight-plans/{plan['id']}/approve").json()["mission_id"]
        assert client.post(f"/missions/{mission_id}/dispatch").json()["state"] == "takeoff"

        with SessionLocal() as db:
            mission = db.get(Mission, mission_id)
            start, forecast = get_mission_start(db, mission), get_edge_forecast(db, mission_id)
            assert forecast is not None and start.extra_survey_dwell_s == forecast["extra_survey_dwell_s"] > 0.0
            assert start.survey_frames == forecast["survey_frames"]

            # A long dwell outlasts the plain route; the mission must still be flying when the plain route would end.
            plain_s = estimate(mission.flight_plan.route, start.battery_pct, start_pos=start.pos).duration_s
            record_mission_start(
                db,
                mission,
                MissionStart(start.lat, start.lon, start.alt_m, start.battery_pct, extra_survey_dwell_s=300.0),
            )
            mission.started_at = datetime.now(UTC) - timedelta(seconds=plain_s + 60.0)
            db.commit()
            assert mission_flight_estimate(db, mission).duration_s == pytest.approx(plain_s + 300.0, abs=1.0)

        flying = ("takeoff", "surveying", "landing")
        assert client.get(f"/missions/{mission_id}").json()["state"] in flying
        assert client.get(f"/missions/{mission_id}/telemetry/latest").status_code == 200
        assert mission_id in [m["id"] for m in client.get("/missions", params={"active": True}).json()]
        # Reads through app.routers.common (sync_active_missions) must not end it at the plain route duration.
        for path in ("/reports", "/reports/1", "/telemetry/latest"):
            client.get(path)
            assert client.get(f"/missions/{mission_id}").json()["state"] in flying, path

        # Past the launch duration, a read through common ends it once, on the same flight.
        with SessionLocal() as db:
            mission = db.get(Mission, mission_id)
            mission.started_at = datetime.now(UTC) - timedelta(seconds=plain_s + 300.0 + 5.0)
            db.commit()
        client.get("/reports")
        with SessionLocal() as db:
            mission = db.get(Mission, mission_id)
            assert mission.state == MissionState.done
            expected_end = mission.started_at + timedelta(seconds=mission_flight_estimate(db, mission).duration_s)
            assert abs((mission.finished_at - expected_end).total_seconds()) < 1.0
        assert client.post("/dev/reset").status_code == 200


def test_common_sync_completes_queued_task(monkeypatch, db: Session):
    """A mission finished by a read through common (not dispatch_tick) has its queue task closed by the next tick."""
    from app.routers.common import sync_active_missions
    from app.services.dispatcher import TaskStatus, dispatch_tick, get_task

    monkeypatch.delenv("PI_WORKER_URL", raising=False)  # mock edge: no Pi configured
    t0 = datetime(2026, 11, 16, 10, 0, tzinfo=UTC)
    task = enqueue_report(db, _report(db, 10.7850, 106.7070, t0), now=t0)
    monkeypatch.setattr("app.routers.common.now_utc", lambda: t0 + timedelta(hours=1))
    sync_active_missions(db)
    mission = db.get(Mission, task.mission_id)
    assert mission.state == MissionState.done
    dispatch_tick(db, now=t0 + timedelta(hours=1))
    assert get_task(db, task.task_id).status == TaskStatus.completed


def test_splice_does_not_count_an_existing_stop_twice(live_pi, db: Session):
    t0 = datetime(2026, 11, 16, 10, 0, tzinfo=UTC)
    set_drone_offline(db, "sim-uav-3", True)
    t1 = enqueue_report(db, _report(db, 10.7850, 106.7070, t0), now=t0, allocator="insertion")
    t_ins = t0 + timedelta(seconds=15.0)
    t2 = enqueue_report(db, _report(db, 10.7855, 106.7075, t_ins), now=t_ins, allocator="insertion")
    assert t2.mission_id == t1.mission_id

    forecast = get_edge_forecast(db, t1.mission_id)
    assert [s["task_id"] for s in forecast["stops"]] == [t1.task_id, t2.task_id]
    start = get_mission_start(db, db.get(Mission, t1.mission_id))
    assert start.extra_survey_dwell_s == pytest.approx(sum(s["dwell_s"] for s in forecast["stops"]), abs=0.01)


def test_recalled_mission_releases_its_forecast_window(live_pi, db: Session):
    t0 = datetime(2026, 11, 16, 10, 0, tzinfo=UTC)
    set_drone_offline(db, "sim-uav-2", True)
    set_drone_offline(db, "sim-uav-3", True)
    task = enqueue_report(db, _report(db, 10.7850, 106.7070, t0), now=t0)
    t_mid = t0 + timedelta(seconds=10.0)
    assert len(dispatcher._live_forecast_windows(db, t_mid)) == 1
    assert dispatcher._live_forecast_windows(db, t_mid, exclude_mission_id=task.mission_id) == []

    recalled = recall_mission(db, task.mission_id, now=t_mid)
    assert recalled.state == MissionState.failed
    old_windows = get_edge_forecast(db, task.mission_id)["windows"]
    t0_epoch = t_mid.timestamp()
    held = [(a, b) for a, b, _ in dispatcher._live_forecast_windows(db, t_mid)]
    assert (old_windows[0][0] - t0_epoch, old_windows[0][1] - t0_epoch) not in held
