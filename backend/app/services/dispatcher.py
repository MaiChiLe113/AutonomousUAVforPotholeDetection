"""Task queue, report merging, baseline auto-dispatch, chaining, and overrides (docs/fleet-plan.md §7 Phase 3)."""

from __future__ import annotations

import enum
import functools
import json
import logging
import os
import threading
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import (
    FLYING_STATES,
    AppMeta,
    FlightPlan,
    Mission,
    MissionState,
    PlanStatus,
    Report,
    ReportStatus,
)
from app.routers.common import (
    complete_mission,
    conflict,
    get_or_404,
    mission_elapsed_s,
    mission_home,
    now_utc,
)
from app.services.allocators import Allocator, get_allocator, target_arrival_times_s
from app.services.fleet import (
    DroneStatus,
    MissionEnd,
    MissionStart,
    get_fleet_state,
    get_mission_start,
    is_drone_offline,
    record_mission_end,
    record_mission_start,
)
from app.services.flight_planner import FlightPlanner, OutOfServiceAreaError
from app.services.safety import SafetyGate, log_decision, mid_flight_check, report_priority
from app.services.simclock import sim_delta, sim_elapsed_s
from config import EDGE_WORKER, ENERGY, FLEET, MOCK, PATHS, THERMAL_EDGE, EnergyConfig, FleetConfig
from edge.worker import AdaptiveEdgePolicy, EdgeWorkerClient
from sim.energy import RouteEstimate, estimate, haversine_m, sim_seconds, wall_seconds
from sim.mock_flight import edge_results, telemetry_at

if TYPE_CHECKING:
    from edge.thermal_model import GatewayQueueSimulator

_TASK_PREFIX = "dispatcher:task:"
_EDGE_FAIL_PREFIX = "dispatcher:edge_fail:"
_PLAN_REPORTS_PREFIX = "dispatcher:plan_reports:"
_SPLICE_BAT_PREFIX = "dispatcher:splice_bat:"
_SURVEY_EXEC_PREFIX = "dispatcher:survey_exec:"
_EDGE_ORBIT_PREFIX = "dispatcher:edge_orbit:"
_EDGE_FORECAST_PREFIX = "dispatcher:edge_forecast:"
_EDGE_CLAIM_PREFIX = "dispatcher:edge_claim:"

log = logging.getLogger(__name__)

# One tick at a time: the background loop and API requests must not allocate the same task twice.
_TICK_LOCK = threading.RLock()  # re-entrant: recall_mission() ticks again from inside a tick


def _locked(fn):
    """Run `fn` holding the tick lock, so state-changing overrides never interleave with a tick."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _TICK_LOCK:
            return fn(*args, **kwargs)

    return wrapper


class TaskStatus(enum.StrEnum):
    queued = "queued"
    held = "held"  # waiting on the ground: the safety gate said no (weather, battery); retried every tick
    dispatched = "dispatched"
    completed = "completed"
    cancelled = "cancelled"
    flagged = "flagged"


@dataclass
class InspectionTask:
    task_id: int
    lat: float
    lon: float
    status: TaskStatus
    created_at: datetime
    queued_at: datetime
    report_ids: list[int]
    drone_id: str | None = None
    plan_id: int | None = None
    mission_id: int | None = None
    retries: int = 0
    decided_by: str = "system"
    failure_reason: str | None = None
    priority: int = 0
    hold_reason: str | None = None
    hold_code: str | None = None


_PENDING = (TaskStatus.queued, TaskStatus.held)


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _clear_hold(task: InspectionTask) -> None:
    task.hold_reason = None
    task.hold_code = None


def _task_key(task_id: int) -> str:
    return f"{_TASK_PREFIX}{task_id}"


def _edge_fail_key(mission_id: int) -> str:
    return f"{_EDGE_FAIL_PREFIX}{mission_id}"


def _upsert_meta(db: Session, key: str, value: str) -> None:
    row = db.get(AppMeta, key)
    if row is None:
        db.add(AppMeta(key=key, value=value))
    else:
        row.value = value


def _serialize_task(task: InspectionTask) -> str:
    return json.dumps(
        {
            "task_id": task.task_id,
            "lat": float(task.lat),
            "lon": float(task.lon),
            "status": task.status.value,
            "created_at": _utc(task.created_at).isoformat(),
            "queued_at": _utc(task.queued_at).isoformat(),
            "report_ids": [int(rid) for rid in task.report_ids],
            "drone_id": task.drone_id,
            "plan_id": task.plan_id,
            "mission_id": task.mission_id,
            "retries": int(task.retries),
            "decided_by": task.decided_by,
            "failure_reason": task.failure_reason,
            "priority": int(task.priority),
            "hold_reason": task.hold_reason,
            "hold_code": task.hold_code,
        }
    )


def _deserialize_task(raw: str) -> InspectionTask:
    data = json.loads(raw)
    created_at = _utc(datetime.fromisoformat(data["created_at"]))
    queued_at = _utc(datetime.fromisoformat(data.get("queued_at") or data["created_at"]))
    return InspectionTask(
        task_id=int(data["task_id"]),
        lat=float(data["lat"]),
        lon=float(data["lon"]),
        status=TaskStatus(data["status"]),
        created_at=created_at,
        queued_at=queued_at,
        report_ids=[int(rid) for rid in data["report_ids"]],
        drone_id=data.get("drone_id"),
        plan_id=data.get("plan_id"),
        mission_id=data.get("mission_id"),
        retries=int(data.get("retries", 0)),
        decided_by=str(data.get("decided_by", "system")),
        failure_reason=data.get("failure_reason"),
        priority=int(data.get("priority", 0)),
        hold_reason=data.get("hold_reason"),
        hold_code=data.get("hold_code"),
    )


def save_task(db: Session, task: InspectionTask, *, commit: bool = False) -> InspectionTask:
    _upsert_meta(db, _task_key(task.task_id), _serialize_task(task))
    if db.info.get("fast_sim"):
        db.info.setdefault("tasks_by_id", {})[task.task_id] = replace(task, report_ids=list(task.report_ids))
    if commit:
        db.commit()
    else:
        db.flush()
    return task


def get_task(db: Session, task_id: int) -> InspectionTask | None:
    if db.info.get("fast_sim") and "tasks_by_id" in db.info:
        cached = db.info["tasks_by_id"].get(task_id)
        if cached is not None:
            return replace(cached, report_ids=list(cached.report_ids))
    row = db.get(AppMeta, _task_key(task_id))
    return _deserialize_task(row.value) if row is not None else None


def list_tasks(db: Session, status: TaskStatus | None = None) -> list[InspectionTask]:
    if db.info.get("fast_sim") and "tasks_by_id" in db.info:
        tasks = [replace(t, report_ids=list(t.report_ids)) for t in db.info["tasks_by_id"].values()]
    else:
        rows = db.scalars(select(AppMeta).where(AppMeta.key.like(f"{_TASK_PREFIX}%"))).all()
        tasks = [_deserialize_task(row.value) for row in rows]
    if status is not None:
        tasks = [t for t in tasks if t.status == status]
    tasks.sort(key=lambda t: (t.created_at, t.task_id))
    return tasks


def list_pending_tasks(db: Session) -> list[InspectionTask]:
    """Tasks waiting for a drone: queued, or held on the ground by the safety gate."""
    return [t for t in list_tasks(db) if t.status in _PENDING]


def get_task_for_report(db: Session, report_id: int) -> InspectionTask | None:
    for task in list_tasks(db):
        if report_id in task.report_ids:
            return task
    return None


def get_tasks_for_mission(db: Session, mission_id: int) -> list[InspectionTask]:
    return [task for task in list_tasks(db) if task.mission_id == mission_id]


def get_task_for_mission(db: Session, mission_id: int) -> InspectionTask | None:
    tasks = get_tasks_for_mission(db, mission_id)
    return tasks[0] if tasks else None


def record_plan_reports(db: Session, plan_id: int, report_ids: list[int], *, commit: bool = False) -> list[int]:
    """Store the ordered list of report IDs served by a single- or multi-stop flight plan."""
    unique = list(dict.fromkeys(int(rid) for rid in report_ids))
    _upsert_meta(db, f"{_PLAN_REPORTS_PREFIX}{plan_id}", json.dumps(unique))
    if commit:
        db.commit()
    else:
        db.flush()
    return unique


def get_plan_reports(db: Session, plan_id: int) -> list[int]:
    """Return all report IDs linked to `plan_id`."""
    row = db.get(AppMeta, f"{_PLAN_REPORTS_PREFIX}{plan_id}")
    if row is not None:
        return [int(rid) for rid in json.loads(row.value)]
    plan = db.get(FlightPlan, plan_id)
    return [plan.report_id] if plan is not None else []


def _add_pre_splice_battery(db: Session, mission_id: int, extra_bat_pct: float) -> None:
    key = f"{_SPLICE_BAT_PREFIX}{mission_id}"
    row = db.get(AppMeta, key)
    prev = float(row.value) if row is not None else 0.0
    _upsert_meta(db, key, f"{prev + max(0.0, extra_bat_pct):.4f}")


def get_pre_splice_battery_used(db: Session, mission_id: int) -> float:
    row = db.get(AppMeta, f"{_SPLICE_BAT_PREFIX}{mission_id}")
    return float(row.value) if row is not None else 0.0


def record_survey_execution(db: Session, task_id: int, payload: dict[str, Any]) -> None:
    """Persist closed-loop shared-gateway survey execution metrics for a task."""
    _upsert_meta(db, f"{_SURVEY_EXEC_PREFIX}{task_id}", json.dumps(payload))
    db.flush()


def list_survey_executions(db: Session) -> dict[int, dict[str, Any]]:
    """Return recorded closed-loop gateway survey outcomes keyed by task_id."""
    rows = db.scalars(select(AppMeta).where(AppMeta.key.like(f"{_SURVEY_EXEC_PREFIX}%"))).all()
    out: dict[int, dict[str, Any]] = {}
    for row in rows:
        tid = int(row.key.removeprefix(_SURVEY_EXEC_PREFIX))
        out[tid] = json.loads(row.value)
    return out


def _apply_gateway_survey(
    db: Session,
    gateway: GatewayQueueSimulator,
    *,
    route: list[dict],
    start_pos: tuple[float, float, float],
    start_battery_pct: float,
    t_event: datetime,
    sim_origin: datetime,
    tasks_for_bid: list[InspectionTask],
    energy_cfg: EnergyConfig,
) -> tuple[float, int | None]:
    """Execute shared-gateway survey inference for every stop in `route`, returning (dwell_s, survey_frames)."""
    arrivals = target_arrival_times_s(
        route,
        start_pos=start_pos,
        start_battery_pct=start_battery_pct,
        energy_cfg=energy_cfg,
    )
    base_t_s = max(0.0, sim_elapsed_s(sim_origin, t_event, energy_cfg))
    total_dwell_s = 0.0
    frames_counts: list[int] = []
    remaining_tasks = list(tasks_for_bid)

    for idx, (stop_xy, rel_arr_s) in enumerate(arrivals):
        matched_task: InspectionTask | None = None
        if remaining_tasks:
            matched_task = min(remaining_tasks, key=lambda t: haversine_m((t.lat, t.lon), stop_xy))
            remaining_tasks.remove(matched_task)
        task_key = (
            f"task-{matched_task.task_id}"
            if matched_task is not None
            else f"stop-{round(stop_xy[0], 5)}-{round(stop_xy[1], 5)}-{idx}"
        )
        abs_arr_s = base_t_s + rel_arr_s + total_dwell_s
        exec_res = gateway.execute_survey(abs_arr_s, task_key=task_key)
        gateway.register_projected_window(exec_res.arrival_s, exec_res.finish_s, task_key=task_key)
        total_dwell_s += exec_res.total_dwell_s
        frames_counts.append(min(MOCK.survey_points, max(1, exec_res.frames_used)))
        if matched_task is not None:
            record_survey_execution(
                db,
                matched_task.task_id,
                {
                    "task_id": matched_task.task_id,
                    "frames_used": exec_res.frames_used,
                    "queue_wait_s": exec_res.total_queue_wait_s,
                    "service_s": exec_res.total_service_s,
                    "downlink_s": exec_res.total_downlink_s,
                    "total_dwell_s": exec_res.total_dwell_s,
                    "peak_temp_c": exec_res.peak_temp_c,
                    "throttled_s": exec_res.throttled_s,
                    "early_exited": exec_res.early_exited,
                    "ground_truth_positive": exec_res.ground_truth_positive,
                    "confirmed": exec_res.confirmed,
                    "imgsz_history": list(exec_res.imgsz_history),
                },
            )

    avg_frames = (
        max(1, min(MOCK.survey_points, round(sum(frames_counts) / len(frames_counts)))) if frames_counts else None
    )
    return round(total_dwell_s, 3), avg_frames


def _sync_task_report_statuses(
    db: Session,
    task: InspectionTask,
    status: ReportStatus,
    *,
    review_note: str | None = None,
) -> None:
    for rid in task.report_ids:
        rep = db.get(Report, rid)
        if rep is not None:
            rep.status = status
            if review_note is not None:
                rep.review_note = review_note


def set_mission_edge_failure(
    db: Session,
    mission_id: int,
    reason: str = "Edge processing timed out",
    *,
    commit: bool = True,
) -> None:
    """Schedule a simulated edge failure for `mission_id` when it reaches completion."""
    _upsert_meta(db, _edge_fail_key(mission_id), reason)
    if commit:
        db.commit()
    else:
        db.flush()


def _pop_edge_failure(db: Session, mission_id: int) -> str | None:
    row = db.get(AppMeta, _edge_fail_key(mission_id))
    if row is None:
        return None
    reason = row.value
    db.delete(row)
    return reason


def _live_flight_kwargs(m_start: MissionStart, gateway: GatewayQueueSimulator | None) -> dict[str, Any]:
    """Launch-forecast dwell and frames for `estimate` / `telemetry_at` in live runs.

    Modeled-gateway (paper) runs keep their original fault handling so published numbers stay reproducible.
    """
    if gateway is not None:
        return {}
    return {
        "extra_survey_dwell_s": m_start.extra_survey_dwell_s,
        "max_survey_waypoints_per_stop": m_start.survey_frames,
    }


def mission_flight_estimate(db: Session, mission: Mission) -> RouteEstimate:
    """The flight fixed at launch: route, start state and forecast survey dwell/frames."""
    m_start = get_mission_start(db, mission)
    return estimate(
        mission.flight_plan.route,
        start_battery_pct=m_start.battery_pct,
        start_pos=m_start.pos,
        **_live_flight_kwargs(m_start, None),
    )


def _complete_mission_tasks(db: Session, mission: Mission) -> None:
    """Mark the finished mission's queue tasks completed and give their reports the mission's result."""
    for task in get_tasks_for_mission(db, mission.id):
        if task.status == TaskStatus.completed:
            continue
        task.status = TaskStatus.completed
        save_task(db, task)
        _sync_task_report_statuses(db, task, mission.report.status)


def advance_mission(db: Session, mission: Mission, now: datetime) -> Mission:
    """Move a flying mission to its state at `now` on the flight fixed at launch.

    The duration includes the launch forecast (survey dwell and frames). When the flight is over the mission
    completes through the shared Pi gateway (or the mock edge without one), exactly as `dispatch_tick` does.
    Used by every read path (`app.routers.common.sync_mission`, `missions.py`). The mission's queue tasks are
    closed by the next tick (`_complete_tasks_of_finished_missions`).
    """
    if mission.state not in FLYING_STATES or mission.started_at is None:
        return mission
    m_start = get_mission_start(db, mission)
    flight = _live_flight_kwargs(m_start, None)
    route = mission.flight_plan.route
    duration = estimate(route, start_battery_pct=m_start.battery_pct, start_pos=m_start.pos, **flight).duration_s
    elapsed = mission_elapsed_s(mission, now)  # simulated seconds (SIM_TIME_SCALE)
    if elapsed >= duration - ENERGY.time_epsilon_s:
        complete_mission_hil_or_sync(db, mission, mission.started_at + sim_delta(duration, ENERGY))
        return mission
    sample = telemetry_at(
        route,
        elapsed,
        mission.flight_plan.drone_id,
        mission_home(),
        start_battery_pct=m_start.battery_pct,
        start_pos=m_start.pos,
        **flight,
    )
    state = MissionState(sample["state"])
    if state in FLYING_STATES and state != mission.state:
        mission.state = state
        db.commit()
    return mission


def forecast_manual_launch(db: Session, mission: Mission, start: MissionStart, now: datetime) -> MissionStart:
    """`start` with the launch forecast added, for a monitor-launched mission (unchanged without a Pi)."""
    live_url = _live_launch_url(db, mission.flight_plan.drone_id)
    if live_url is None:
        return start
    report = mission.report
    task = InspectionTask(report.id, report.lat, report.lon, TaskStatus.dispatched, now, now, [report.id])
    dwell_s, frames, record = _forecast_live_survey(
        db,
        live_url,
        route=mission.flight_plan.route,
        start_pos=start.pos,
        start_battery_pct=start.battery_pct,
        t_event=now,
        tasks=[task],
        energy_cfg=ENERGY,
        mission_id=mission.id,
    )
    if record is not None:
        _store_edge_forecast(db, mission.id, record)
    return replace(start, extra_survey_dwell_s=dwell_s, survey_frames=frames)


def _fail_mission_edge(
    db: Session,
    mission: Mission,
    t_event: datetime,
    reason: str,
    fleet_cfg: FleetConfig,
    energy_cfg: EnergyConfig,
    *,
    gateway: GatewayQueueSimulator | None = None,
    sim_origin: datetime | None = None,
) -> None:
    m_start = get_mission_start(db, mission, fleet_cfg=fleet_cfg, energy_cfg=energy_cfg)
    est = estimate(
        mission.flight_plan.route,
        start_battery_pct=m_start.battery_pct,
        start_pos=m_start.pos,
        cfg=energy_cfg,
        **_live_flight_kwargs(m_start, gateway),
    )
    elapsed_s = (
        max(0.0, sim_elapsed_s(_utc(mission.started_at), t_event, energy_cfg))
        if mission.started_at is not None
        else est.duration_s
    )
    base = (fleet_cfg.base_lat, fleet_cfg.base_lon, fleet_cfg.base_alt_m)
    sample = telemetry_at(
        mission.flight_plan.route,
        elapsed_s,
        mission.flight_plan.drone_id,
        base,
        start_battery_pct=m_start.battery_pct,
        start_pos=m_start.pos,
        energy_cfg=energy_cfg,
        **_live_flight_kwargs(m_start, gateway),
    )
    record_mission_end(
        db,
        mission,
        MissionEnd(sample["lat"], sample["lon"], sample["altitude_m"], sample["battery_pct"], recalled=False),
    )
    mission.state = MissionState.failed
    mission.finished_at = t_event
    log_decision(
        db,
        "abort",
        "edge_failure",
        f"{mission.flight_plan.drone_id} aborted: {reason}",
        at=t_event,
        drone_id=mission.flight_plan.drone_id,
        report_id=mission.report_id,
    )

    after_s = max(0.0, sim_elapsed_s(_utc(sim_origin), _utc(t_event), energy_cfg)) if sim_origin is not None else 0.0
    for task in get_tasks_for_mission(db, mission.id):
        if gateway is not None:
            gateway.cancel_task_reservations(f"task-{task.task_id}", after_s=after_s)
        if task.retries < fleet_cfg.max_task_retries:
            task.retries += 1
            task.status = TaskStatus.queued
            task.queued_at = t_event
            task.drone_id = None
            task.plan_id = None
            task.mission_id = None
            task.failure_reason = reason
            _clear_hold(task)
            _sync_task_report_statuses(db, task, ReportStatus.under_review)
        else:
            task.status = TaskStatus.flagged
            task.failure_reason = reason
            _sync_task_report_statuses(
                db, task, ReportStatus.under_review, review_note=f"Flagged for monitor: {reason}"
            )
        save_task(db, task)
    db.flush()


@_locked
def fail_mission_edge(
    db: Session,
    mission_id: int,
    reason: str = "Edge processing timed out",
    now: datetime | None = None,
    *,
    fleet_cfg: FleetConfig = FLEET,
    energy_cfg: EnergyConfig = ENERGY,
) -> Mission:
    """Immediately fail a flying mission due to edge error/timeout and requeue once (S8)."""
    t_now = _utc(now or now_utc())
    mission = get_or_404(db, Mission, mission_id, "Mission")
    if mission.state not in FLYING_STATES:
        raise conflict(f"Mission {mission_id} is {mission.state.value}; only a flying mission can fail")
    _pop_edge_failure(db, mission.id)
    _fail_mission_edge(db, mission, t_now, reason, fleet_cfg, energy_cfg)
    dispatch_tick(db, t_now, fleet_cfg=fleet_cfg, energy_cfg=energy_cfg)
    db.commit()
    db.refresh(mission)
    return mission


def _requeue_mission_task(
    db: Session,
    mission: Mission,
    t_event: datetime,
    *,
    decided_by: str,
    reason: str,
) -> list[InspectionTask]:
    tasks = get_tasks_for_mission(db, mission.id)
    if not tasks:
        fallback = get_task_for_report(db, mission.report_id)
        if fallback is not None:
            tasks = [fallback]
        else:
            report = mission.report
            tasks = [
                InspectionTask(
                    task_id=report.id,
                    lat=report.lat,
                    lon=report.lon,
                    status=TaskStatus.queued,
                    created_at=_utc(report.created_at),
                    queued_at=t_event,
                    report_ids=[report.id],
                    priority=report_priority(report),
                )
            ]
    for task in tasks:
        task.status = TaskStatus.queued
        task.queued_at = t_event
        task.drone_id = None
        task.plan_id = None
        task.mission_id = None
        task.decided_by = decided_by
        task.failure_reason = reason
        _clear_hold(task)
        save_task(db, task)
        _sync_task_report_statuses(db, task, ReportStatus.under_review)
    return tasks


def _handle_offline_flying_missions(
    db: Session,
    now: datetime,
    fleet_cfg: FleetConfig,
    energy_cfg: EnergyConfig,
    *,
    gateway: GatewayQueueSimulator | None = None,
    sim_origin: datetime | None = None,
) -> None:
    active = list(
        db.scalars(
            select(Mission)
            .where(Mission.state.in_(FLYING_STATES), Mission.started_at.is_not(None))
            .order_by(Mission.started_at.asc(), Mission.id.asc())
        ).all()
    )
    base = (fleet_cfg.base_lat, fleet_cfg.base_lon, fleet_cfg.base_alt_m)
    for m in active:
        drone_id = m.flight_plan.drone_id
        if not is_drone_offline(db, drone_id):
            continue
        m_start = get_mission_start(db, m, fleet_cfg=fleet_cfg, energy_cfg=energy_cfg)
        elapsed_s = max(0.0, sim_elapsed_s(_utc(m.started_at), now, energy_cfg)) if m.started_at else 0.0
        sample = telemetry_at(
            m.flight_plan.route,
            elapsed_s,
            drone_id,
            base,
            start_battery_pct=m_start.battery_pct,
            start_pos=m_start.pos,
            energy_cfg=energy_cfg,
            **_live_flight_kwargs(m_start, gateway),
        )
        record_mission_end(
            db,
            m,
            MissionEnd(sample["lat"], sample["lon"], sample["altitude_m"], sample["battery_pct"], recalled=True),
        )
        m.state = MissionState.failed
        m.finished_at = now
        log_decision(
            db,
            "abort",
            "offline",
            f"{drone_id} went offline mid-flight",
            at=now,
            drone_id=drone_id,
            report_id=m.report_id,
        )
        requeued = _requeue_mission_task(db, m, now, decided_by="system", reason=f"Drone {drone_id} went offline")
        if gateway is not None:
            after_s = (
                max(0.0, sim_elapsed_s(_utc(sim_origin), _utc(now), energy_cfg)) if sim_origin is not None else 0.0
            )
            for t in requeued:
                gateway.cancel_task_reservations(f"task-{t.task_id}", after_s=after_s)
        db.flush()


def _mark_tasks_dispatched(
    db: Session,
    tasks_for_bid: list[InspectionTask],
    *,
    drone_id: str,
    plan_id: int,
    mission_id: int,
) -> None:
    for t in tasks_for_bid:
        t.status = TaskStatus.dispatched
        t.drone_id = drone_id
        t.plan_id = plan_id
        t.mission_id = mission_id
        t.decided_by = "system"
        _clear_hold(t)
        save_task(db, t)
        _sync_task_report_statuses(db, t, ReportStatus.uav_dispatched)


def _log_launch(
    db: Session,
    at: datetime,
    drone_id: str,
    tasks: list[InspectionTask],
    battery_pct: float,
    gate: SafetyGate,
    *,
    inserted: bool = False,
) -> None:
    report_ids = [rid for t in tasks for rid in t.report_ids]
    wx = gate.weather
    verb = "Added report" if inserted else "Launched for report"
    log_decision(
        db,
        "launch",
        "go",
        f"{drone_id} {verb} {', '.join(str(r) for r in report_ids)}: battery {battery_pct:.0f}%, "
        f"wind {wx.wind_mps:.1f} m/s, {'rain' if wx.rain else 'no rain'}",
        at=at,
        drone_id=drone_id,
        report_id=report_ids[0] if report_ids else None,
    )


def _update_holds(
    db: Session,
    eligible: list[InspectionTask],
    launched_task_ids: set[int],
    gate: SafetyGate,
    at: datetime,
) -> None:
    """Hold the tasks the gate blocked; release held tasks the gate cleared but that no drone took yet."""
    for task in eligible:
        if task.task_id in launched_task_ids:
            continue
        blocked = gate.blocked(task.task_id)
        if blocked is not None:
            first_time = task.status != TaskStatus.held or task.hold_code != blocked.code
            task.status = TaskStatus.held
            task.hold_reason = blocked.reason
            task.hold_code = blocked.code
            save_task(db, task)
            if first_time:
                log_decision(
                    db,
                    "hold",
                    blocked.code,
                    blocked.reason,
                    at=at,
                    report_id=task.report_ids[0] if task.report_ids else None,
                )
        elif task.status == TaskStatus.held:  # the gate no longer blocks it: it only waits for a drone now
            task.status = TaskStatus.queued
            _clear_hold(task)
            save_task(db, task)


def _allocate_at(
    db: Session,
    t_event: datetime,
    fleet_cfg: FleetConfig,
    energy_cfg: EnergyConfig,
    *,
    allocator: str | None = None,
    allocator_obj: Allocator | None = None,
    gateway: GatewayQueueSimulator | None = None,
    sim_origin: datetime | None = None,
) -> list[Mission]:
    """Assign eligible queued or held tasks with the configured allocator (`baseline`, `auction`, `insertion`,
    `cta`), behind the safety gate.

    A task the gate blocks (weather, battery) becomes `held` with a reason; it is retried on every tick and
    launches by itself once the gate says go. Every launch and every new hold goes to the decision log."""
    eligible = [t for t in list_pending_tasks(db) if _utc(t.queued_at) <= t_event]
    if not eligible:
        return []

    alloc = allocator_obj if allocator_obj is not None else get_allocator(allocator or fleet_cfg.allocator)
    fleet = get_fleet_state(db, t_event, fleet_cfg=fleet_cfg, energy_cfg=energy_cfg)
    gate = SafetyGate(db, t_event, fleet_cfg=fleet_cfg, energy_cfg=energy_cfg)
    if gateway is not None and hasattr(alloc, "allocate_with_gateway"):
        winning_bids = alloc.allocate_with_gateway(  # type: ignore[attr-defined]
            db,
            eligible,
            fleet,
            t_event,
            gateway=gateway,
            sim_origin=sim_origin or t_event,
            fleet_cfg=fleet_cfg,
            energy_cfg=energy_cfg,
            gate=gate,
        )
    else:
        winning_bids = alloc.allocate(
            db, eligible, fleet, t_event, fleet_cfg=fleet_cfg, energy_cfg=energy_cfg, gate=gate
        )

    planner = FlightPlanner(energy=energy_cfg, fleet=fleet_cfg)
    by_id = {t.task_id: t for t in eligible}
    dispatched: list[Mission] = []
    launched_task_ids: set[int] = set()

    for bid in winning_bids:
        if bid.free_in_s > 0.0:
            continue
        task_ids = list(bid.grouped_task_ids) if bid.grouped_task_ids else [bid.task_id]
        tasks_for_bid = [by_id[tid] for tid in task_ids if tid in by_id]
        if not tasks_for_bid:
            continue
        targets = list(bid.ordered_targets) if bid.ordered_targets else [(t.lat, t.lon) for t in tasks_for_bid]

        if bid.insert_into_mission_id is not None:
            mission = db.get(Mission, bid.insert_into_mission_id)
            if mission is None:
                continue
            prev_start = get_mission_start(db, mission, fleet_cfg=fleet_cfg, energy_cfg=energy_cfg)
            _add_pre_splice_battery(db, mission.id, prev_start.battery_pct - bid.start_battery_pct)
            new_prop = planner.propose_multi(
                targets,
                drone_id=bid.drone_id,
                start_pos=bid.start_pos,
                start_battery_pct=bid.start_battery_pct,
                return_to_home=False,
            )
            # Only run gateway inference for the newly spliced task(s); retain existing dwell for prior stops.
            if gateway is not None:
                counted_ids = set(list_survey_executions(db))
            else:
                prev_forecast = get_edge_forecast(db, mission.id)
                counted_ids = {s["task_id"] for s in prev_forecast["stops"]} if prev_forecast else set()
            new_only = [t for t in tasks_for_bid if t.task_id not in counted_ids]
            if gateway is not None and new_only:
                added_dwell, added_frames = _apply_gateway_survey(
                    db,
                    gateway,
                    route=new_prop.route,
                    start_pos=bid.start_pos,
                    start_battery_pct=bid.start_battery_pct,
                    t_event=t_event,
                    sim_origin=sim_origin or t_event,
                    tasks_for_bid=new_only,
                    energy_cfg=energy_cfg,
                )
                extra_dwell = round(prev_start.extra_survey_dwell_s + added_dwell, 3)
                survey_frames = added_frames or prev_start.survey_frames
            elif new_only and (live_url := _live_launch_url(db, bid.drone_id)):
                added_dwell, added_frames, forecast = _forecast_live_survey(
                    db,
                    live_url,
                    route=new_prop.route,
                    start_pos=bid.start_pos,
                    start_battery_pct=bid.start_battery_pct,
                    t_event=t_event,
                    tasks=new_only,
                    energy_cfg=energy_cfg,
                    mission_id=mission.id,
                )
                extra_dwell = round(prev_start.extra_survey_dwell_s + added_dwell, 3)
                survey_frames = added_frames or prev_start.survey_frames
                if forecast is not None:
                    _store_edge_forecast(db, mission.id, forecast)
            else:
                extra_dwell = prev_start.extra_survey_dwell_s
                survey_frames = prev_start.survey_frames
            mission.flight_plan.route = list(new_prop.route)
            mission.started_at = t_event
            record_mission_start(
                db,
                mission,
                MissionStart(
                    bid.start_pos[0],
                    bid.start_pos[1],
                    bid.start_pos[2],
                    bid.start_battery_pct,
                    extra_survey_dwell_s=extra_dwell,
                    survey_frames=survey_frames,
                ),
            )
            combined_reports = get_plan_reports(db, mission.flight_plan_id) + [
                rid for t in tasks_for_bid for rid in t.report_ids
            ]
            record_plan_reports(db, mission.flight_plan_id, combined_reports)
            _mark_tasks_dispatched(
                db,
                tasks_for_bid,
                drone_id=bid.drone_id,
                plan_id=mission.flight_plan_id,
                mission_id=mission.id,
            )
            _log_launch(db, t_event, bid.drone_id, tasks_for_bid, bid.start_battery_pct, gate, inserted=True)
            launched_task_ids.update(t.task_id for t in tasks_for_bid)
            db.flush()
            if mission not in dispatched:
                dispatched.append(mission)
            continue

        proposal = planner.propose_multi(
            targets,
            drone_id=bid.drone_id,
            start_pos=bid.start_pos,
            start_battery_pct=bid.start_battery_pct,
            return_to_home=False,
        )
        forecast: dict[str, Any] | None = None
        if gateway is not None:
            extra_dwell, survey_frames = _apply_gateway_survey(
                db,
                gateway,
                route=proposal.route,
                start_pos=bid.start_pos,
                start_battery_pct=bid.start_battery_pct,
                t_event=t_event,
                sim_origin=sim_origin or t_event,
                tasks_for_bid=tasks_for_bid,
                energy_cfg=energy_cfg,
            )
        elif live_url := _live_launch_url(db, bid.drone_id):
            extra_dwell, survey_frames, forecast = _forecast_live_survey(
                db,
                live_url,
                route=proposal.route,
                start_pos=bid.start_pos,
                start_battery_pct=bid.start_battery_pct,
                t_event=t_event,
                tasks=tasks_for_bid,
                energy_cfg=energy_cfg,
            )
        else:
            extra_dwell, survey_frames = 0.0, None
        plan = FlightPlan(
            report_id=tasks_for_bid[0].task_id,
            drone_id=bid.drone_id,
            altitude_m=proposal.altitude_m,
            survey_radius_m=proposal.survey_radius_m,
            route=list(proposal.route),
            status=PlanStatus.approved,
            decision_reason="Approved by system",
            decided_at=t_event,
        )
        db.add(plan)
        db.flush()

        mission = Mission(
            flight_plan_id=plan.id,
            report_id=tasks_for_bid[0].task_id,
            state=MissionState.takeoff,
            started_at=t_event,
        )
        db.add(mission)
        db.flush()

        record_mission_start(
            db,
            mission,
            MissionStart(
                bid.start_pos[0],
                bid.start_pos[1],
                bid.start_pos[2],
                bid.start_battery_pct,
                extra_survey_dwell_s=extra_dwell,
                survey_frames=survey_frames,
            ),
        )
        if forecast is not None:
            _store_edge_forecast(db, mission.id, forecast)
        record_plan_reports(db, plan.id, [rid for t in tasks_for_bid for rid in t.report_ids])
        _mark_tasks_dispatched(
            db,
            tasks_for_bid,
            drone_id=bid.drone_id,
            plan_id=plan.id,
            mission_id=mission.id,
        )
        _log_launch(db, t_event, bid.drone_id, tasks_for_bid, bid.start_battery_pct, gate)
        launched_task_ids.update(t.task_id for t in tasks_for_bid)
        db.flush()
        dispatched.append(mission)

    _update_holds(db, eligible, launched_task_ids, gate, t_event)
    return dispatched


def _live_gateway_url(db: Session, drone_id: str) -> str | None:
    """The real Pi worker URL when this drone's frames go to it, else None.

    Offline scenario/paper runs (`offline_sim` / `fast_sim` sessions) simulate the gateway and never call the Pi.
    """
    if db.info.get("offline_sim") or db.info.get("fast_sim"):
        return None
    worker_url = os.getenv("PI_WORKER_URL") or EDGE_WORKER.worker_url
    if not worker_url:
        return None
    if not (EDGE_WORKER.shared_gateway or drone_id == EDGE_WORKER.pi_drone_id):
        return None
    return worker_url


def _live_launch_url(db: Session, drone_id: str) -> str | None:
    """Pi URL when a live launch should forecast its gateway survey (live orbits only), else None."""
    return _live_gateway_url(db, drone_id) if EDGE_WORKER.live_orbit else None


def _read_pi_health(worker_url: str) -> dict[str, Any] | None:
    """The Pi worker's /health (temperature, queue depth), or None if it does not answer in time."""
    try:
        with httpx.Client(
            base_url=worker_url.rstrip("/"), timeout=EDGE_WORKER.health_timeout_s, trust_env=False
        ) as client:
            res = client.get("/health")
            res.raise_for_status()
            return dict(res.json())
    except Exception as exc:
        log.warning("Pi gateway /health unavailable at launch (%s); forecasting from an idle Pi", exc)
        return None


def get_edge_forecast(db: Session, mission_id: int) -> dict[str, Any] | None:
    """Launch forecast of survey dwell and frames stored for a live mission."""
    row = db.get(AppMeta, f"{_EDGE_FORECAST_PREFIX}{mission_id}")
    return json.loads(row.value) if row is not None else None


def _live_forecast_windows(
    db: Session, t_event: datetime, exclude_mission_id: int | None = None
) -> list[tuple[float, float, str]]:
    """Forecast survey windows of other flying missions still ahead of `t_event`, in simulated seconds from it.

    Windows are stored as wall-clock epochs (like every stored time); offsets are converted with the sim clock.
    """
    flying_ids = db.scalars(select(Mission.id).where(Mission.state.in_(FLYING_STATES))).all()
    t0 = _utc(t_event).timestamp()
    out: list[tuple[float, float, str]] = []
    for mission_id in flying_ids:
        record = get_edge_forecast(db, mission_id) if mission_id != exclude_mission_id else None
        for start_epoch, end_epoch, task_key in (record or {}).get("windows", []):
            if end_epoch > t0:
                out.append((sim_seconds(start_epoch - t0), sim_seconds(end_epoch - t0), str(task_key)))
    return out


def _forecast_live_survey(
    db: Session,
    worker_url: str,
    *,
    route: list[dict],
    start_pos: tuple[float, float, float],
    start_battery_pct: float,
    t_event: datetime,
    tasks: list[InspectionTask],
    energy_cfg: EnergyConfig,
    mission_id: int | None = None,
) -> tuple[float, int | None, dict[str, Any] | None]:
    """Forecast gateway dwell and early-exit frames for `tasks` at launch: (extra_dwell_s, survey_frames, record).

    Uses the same gateway model as the offline runs (Pi-fitted thermal parameters and vision calibration),
    started from the Pi's live temperature and the forecast windows of other live missions. The result goes into
    the mission's start values, so its duration and battery are fixed at launch. Any error gives no forecast.
    """
    try:
        from edge.thermal_model import GatewayQueueSimulator, ThermalParams, VisionCalibration

        health = _read_pi_health(worker_url)
        temp_c = health.get("temp_c") if health else None
        params_p, vision_p = EDGE_WORKER.thermal_params_path, EDGE_WORKER.vision_calibration_path
        params = ThermalParams.from_json(params_p) if params_p.is_file() else ThermalParams()
        vision = VisionCalibration.from_json(vision_p) if vision_p.is_file() else VisionCalibration()
        sim = GatewayQueueSimulator(
            params=params,
            vision=vision,
            initial_temp_c=float(temp_c) if temp_c is not None else None,
            energy_cfg=energy_cfg,
        )
        for start_s, end_s, task_key in _live_forecast_windows(db, t_event, exclude_mission_id=mission_id):
            sim.register_projected_window(start_s, end_s, task_key=task_key)

        arrivals = target_arrival_times_s(
            route, start_pos=start_pos, start_battery_pct=start_battery_pct, energy_cfg=energy_cfg
        )
        if not arrivals:
            return 0.0, None, None
        # Each task is surveyed at the route stop nearest to it; forecast in flight order.
        stop_of = {
            t.task_id: min(range(len(arrivals)), key=lambda i, t=t: haversine_m((t.lat, t.lon), arrivals[i][0]))
            for t in tasks
        }
        t0_epoch = _utc(t_event).timestamp()
        total_dwell_s = 0.0
        stops: list[dict[str, Any]] = []
        windows: list[list[Any]] = []
        for task in sorted(tasks, key=lambda t: arrivals[stop_of[t.task_id]][1]):
            arrival_s = arrivals[stop_of[task.task_id]][1] + total_dwell_s
            fc = sim.forecast_survey(arrival_s)
            key = f"task-{task.task_id}"
            sim.register_projected_window(arrival_s, arrival_s + fc.total_dwell_s, task_key=key)
            total_dwell_s += fc.total_dwell_s
            start_wall = t0_epoch + wall_seconds(arrival_s, energy_cfg)
            windows.append([start_wall, start_wall + wall_seconds(fc.total_dwell_s, energy_cfg), key])
            stops.append(
                {
                    "task_id": task.task_id,
                    "arrival_s": round(arrival_s, 3),
                    "dwell_s": fc.total_dwell_s,
                    "queue_wait_s": fc.queue_wait_s,
                    "service_s": fc.service_s,
                    "expected_frames": fc.expected_frames,
                    "imgsz": fc.chosen_imgsz,
                    "end_temp_c": fc.end_temp_c,
                }
            )
        mean_frames = sum(s["expected_frames"] for s in stops) / len(stops)
        survey_frames = max(1, min(MOCK.survey_points, round(mean_frames)))
        record = {
            "launched_at": _utc(t_event).isoformat(),
            "pi_temp_c": temp_c,
            "telemetry": "live" if health else "unavailable",
            "thermal_params_calibrated": params.calibrated,
            "vision_calibrated": vision.calibrated,
            "extra_survey_dwell_s": round(total_dwell_s, 3),
            "survey_frames": survey_frames,
            "stops": stops,
            "windows": windows,
        }
        return round(total_dwell_s, 3), survey_frames, record
    except Exception as exc:
        log.warning("Launch survey forecast failed (%s); using the energy model without gateway dwell", exc)
        return 0.0, None, None


def _store_edge_forecast(db: Session, mission_id: int, record: dict[str, Any]) -> None:
    """Save a launch forecast; a spliced task adds its stops and windows to the mission's existing forecast."""
    prev = get_edge_forecast(db, mission_id)
    if prev is not None:
        record = {
            **record,
            "extra_survey_dwell_s": round(prev["extra_survey_dwell_s"] + record["extra_survey_dwell_s"], 3),
            "stops": prev["stops"] + record["stops"],
            "windows": prev["windows"] + record["windows"],
        }
    _upsert_meta(db, f"{_EDGE_FORECAST_PREFIX}{mission_id}", json.dumps(record))


def _report_frame(report: Report) -> Path | None:
    """The report photo on disk (uploaded media first, then the seed copy), or None."""
    if not report.photo_path:
        return None
    photo_rel = Path(report.photo_path)
    for candidate in (PATHS.media_dir / photo_rel, MOCK.media_seed_dir / photo_rel.name):
        if candidate.is_file():
            return candidate
    return None


def _orbit_frames(report: Report, n_frames: int) -> tuple[list[Path], str]:
    """Recorded aerial views sent to the gateway at each survey waypoint, and where they came from.

    With `HIL_ORBIT_SITES_DIR` / `EDGE_WORKER.orbit_sites_dir` set to a `scripts/build_hil_sites.py` folder, the
    report maps to one site by id and that site's views are used. Otherwise the report photo stands in for every
    waypoint (mock: the Pi sees the same frame each time, so early exit decides after `early_exit_min_hits` frames).
    """
    sites_dir_raw = os.getenv("HIL_ORBIT_SITES_DIR") or EDGE_WORKER.orbit_sites_dir
    if sites_dir_raw:
        sites_dir = Path(sites_dir_raw)
        try:
            sites = json.loads((sites_dir / "manifest.json").read_text(encoding="utf-8"))["sites"]
        except (OSError, ValueError, KeyError) as exc:
            log.warning("Orbit sites manifest unreadable in %s (%s); using the report photo", sites_dir, exc)
            sites = []
        if sites:
            site = sites[report.id % len(sites)]
            views = [sites_dir / str(site["site_id"]) / str(v) for v in site.get("views", [])]
            frames = [p for p in views if p.is_file()][:n_frames]
            if frames:
                return frames, f"site:{site['site_id']}"
    photo = _report_frame(report)
    return ([photo] * n_frames if photo is not None else []), "report_photo"


def get_edge_orbit(db: Session, mission_id: int) -> dict[str, Any] | None:
    """Survey-orbit summary stored when a mission completed through the shared Pi gateway."""
    row = db.get(AppMeta, f"{_EDGE_ORBIT_PREFIX}{mission_id}")
    return json.loads(row.value) if row is not None else None


def _run_survey_orbit(
    db: Session,
    hil: EdgeWorkerClient,
    mission: Mission,
    server: list[dict],
    frames: list[Path],
    source: str,
) -> list[dict]:
    """Fly the survey orbit against the shared Pi: GCS early exit, Pi resolution/thread governor.

    Returns the edge detections to store: all orbit detections when the orbit confirms damage, else none.
    If the Pi fails mid-orbit, falls back to the mock edge (logged, never silent).
    """
    report = mission.report
    try:
        orbit = hil.infer_survey_orbit(
            f"{mission.flight_plan.drone_id}-m{mission.id}",  # label only: makes frame ids unique per mission
            frames,
            (report.lat, report.lon),
            altitude_m=mission.flight_plan.altitude_m,
            policy=AdaptiveEdgePolicy(THERMAL_EDGE),
        )
    except Exception as exc:
        log.warning("Pi gateway orbit failed for mission %s (%s); falling back to mock edge", mission.id, exc)
        _upsert_meta(
            db, f"{_EDGE_ORBIT_PREFIX}{mission.id}", json.dumps({"source": source, "fallback": True, "error": str(exc)})
        )
        return edge_results(server, (report.lat, report.lon), altitude_m=mission.flight_plan.altitude_m)

    summary = {
        "source": source,
        "fallback": False,
        "frames_available": len(frames),
        "frames_used": orbit.frames_used,
        "early_exited": orbit.early_exited,
        "confirmed": orbit.confirmed,
        "imgsz_history": list(orbit.imgsz_history),
        "total_latency_ms": orbit.total_latency_ms,
        "total_queue_wait_ms": orbit.total_queue_wait_ms,
        "peak_temp_c": orbit.peak_temp_c,
        # Measured Pi time (service + queue, no downlink) next to the launch forecast that set duration/battery.
        "measured_pi_s": round((orbit.total_latency_ms + orbit.total_queue_wait_ms) / 1000.0, 3),
    }
    forecast = get_edge_forecast(db, mission.id)
    if forecast is not None:
        summary["forecast_dwell_s"] = forecast["extra_survey_dwell_s"]
        summary["forecast_frames"] = forecast["survey_frames"]
    _upsert_meta(db, f"{_EDGE_ORBIT_PREFIX}{mission.id}", json.dumps(summary))
    return orbit.detections if orbit.confirmed else []


def _claim_pi_completion(db: Session, mission: Mission) -> bool:
    """Take the one right to run this mission's Pi orbit; False when another request already holds it.

    The dashboard polls several read endpoints that each finish a due mission, and the orbit takes seconds,
    so without this every poll in that window would send the orbit to the Pi again. The claim is an AppMeta
    row with a unique key, committed before the Pi is called: the INSERT succeeds for exactly one caller. A
    claim older than `EDGE_WORKER.orbit_claim_timeout_s` (wall clock) is treated as crashed and taken over.
    """
    key = f"{_EDGE_CLAIM_PREFIX}{mission.id}"
    stamp = datetime.now(UTC)
    db.commit()  # the rollback below must not discard the caller's pending work
    row = db.get(AppMeta, key, populate_existing=True)
    claimed = False
    if row is None:
        db.add(AppMeta(key=key, value=stamp.isoformat()))
        try:
            db.commit()
            claimed = True
        except IntegrityError:  # another request inserted it first
            db.rollback()
            row = db.get(AppMeta, key, populate_existing=True)
            if row is None:  # gone again (database reset): let the next poll retry
                return False
    if not claimed:
        assert row is not None
        age_s = (stamp - datetime.fromisoformat(row.value)).total_seconds()
        if age_s < EDGE_WORKER.orbit_claim_timeout_s:
            return False
        taken = db.execute(
            update(AppMeta)
            .where(AppMeta.key == key, AppMeta.value == row.value)
            .values(value=stamp.isoformat())
            .execution_options(synchronize_session=False)
        )
        db.commit()
        if taken.rowcount != 1:
            return False
        log.warning("Pi orbit claim for mission %s was %.0f s old; taking it over", mission.id, age_s)
    db.refresh(mission)  # another request may have completed it before our claim
    return mission.state in FLYING_STATES


def complete_mission_hil_or_sync(
    db: Session, mission: Mission, finished_at: datetime, *, use_hil: bool = True
) -> Mission:
    """Complete a finished mission via the shared ground-station Pi gateway (`PI_WORKER_URL`) or mock edge.

    With the Pi, only the request that wins `_claim_pi_completion` runs the orbit; the others return the
    mission unchanged (still flying) and see it done once the orbit ends.
    """
    if mission.state not in FLYING_STATES:
        return mission
    report = mission.report
    server = [
        {
            "id": d.id,
            "cls": d.cls,
            "confidence": d.confidence,
            "box_xyxy": d.box_xyxy,
            "flagged_wrong": d.flagged_wrong,
        }
        for d in report.detections
    ]

    worker_url = _live_gateway_url(db, mission.flight_plan.drone_id)
    if use_hil and worker_url:
        if not _claim_pi_completion(db, mission):
            return mission
        hil = EdgeWorkerClient(cfg=replace(EDGE_WORKER, worker_url=worker_url), shared_gateway=True)
        try:
            frames, source = (
                _orbit_frames(report, THERMAL_EDGE.max_survey_frames) if EDGE_WORKER.live_orbit else ([], "")
            )
            if frames:
                edge = _run_survey_orbit(db, hil, mission, server, frames, source)
            else:
                edge, _ = hil.infer_mission(
                    mission.flight_plan.drone_id,
                    server,
                    (report.lat, report.lon),
                    altitude_m=mission.flight_plan.altitude_m,
                    frame_path=_report_frame(report),
                )
        finally:
            hil.close()
        complete_mission(db, mission, finished_at, edge)
        return mission

    edge = edge_results(server, (report.lat, report.lon), altitude_m=mission.flight_plan.altitude_m)
    complete_mission(db, mission, finished_at, edge)
    return mission


def _complete_tasks_of_finished_missions(db: Session) -> None:
    """Close dispatched tasks whose mission is already done.

    The tick loop below closes a task when it finishes the mission itself, but reads (GET /fleet, /reports,
    /missions via sync_mission) and POST /missions/{id}/results can finish a mission first; the loop then
    never sees it as flying and the task would stay "dispatched" forever."""
    for task in list_tasks(db, TaskStatus.dispatched):
        if task.mission_id is None:
            continue
        mission = db.get(Mission, task.mission_id)
        if mission is None or mission.state != MissionState.done:
            continue
        task.status = TaskStatus.completed
        save_task(db, task)
        _sync_task_report_statuses(db, task, mission.report.status)


def dispatch_tick(
    db: Session,
    now: datetime | None = None,
    *,
    allocator: str | None = None,
    allocator_obj: Allocator | None = None,
    gateway: GatewayQueueSimulator | None = None,
    sim_origin: datetime | None = None,
    fleet_cfg: FleetConfig = FLEET,
    energy_cfg: EnergyConfig = ENERGY,
    weather_check: bool = True,
) -> list[Mission]:
    """Advance active missions, handle offline/edge failures, recall in bad weather, chain returning drones,
    and dispatch queued or held tasks (behind the safety gate).

    `weather_check=False` skips the mid-flight recall check (used by the tick nested inside a recall)."""
    with _TICK_LOCK:
        return _dispatch_tick(
            db,
            now,
            allocator=allocator,
            allocator_obj=allocator_obj,
            gateway=gateway,
            sim_origin=sim_origin,
            fleet_cfg=fleet_cfg,
            energy_cfg=energy_cfg,
            weather_check=weather_check,
        )


def _dispatch_tick(
    db: Session,
    now: datetime | None,
    *,
    allocator: str | None,
    allocator_obj: Allocator | None,
    gateway: GatewayQueueSimulator | None,
    sim_origin: datetime | None,
    fleet_cfg: FleetConfig,
    energy_cfg: EnergyConfig,
    weather_check: bool,
) -> list[Mission]:
    t_now = _utc(now or now_utc())
    dispatched: list[Mission] = []

    if gateway is not None and sim_origin is not None:
        gateway.prune_windows_before(max(0.0, sim_elapsed_s(_utc(sim_origin), t_now, energy_cfg)))

    _complete_tasks_of_finished_missions(db)
    _handle_offline_flying_missions(db, t_now, fleet_cfg, energy_cfg, gateway=gateway, sim_origin=sim_origin)
    if weather_check:
        mid_flight_check(db, t_now, fleet_cfg=fleet_cfg, energy_cfg=energy_cfg)

    while True:
        active = list(
            db.scalars(
                select(Mission)
                .where(Mission.state.in_(FLYING_STATES), Mission.started_at.is_not(None))
                .order_by(Mission.started_at.asc(), Mission.id.asc())
            ).all()
        )
        ready_missions: list[tuple[datetime, Mission]] = []
        use_fast = bool(db.info.get("fast_sim"))
        active_cache = db.info.setdefault("active_est_cache", {}) if use_fast else None
        for m in active:
            assert m.started_at is not None
            started_utc = _utc(m.started_at)
            route = m.flight_plan.route
            c_key = (m.id, started_utc, len(route), energy_cfg, fleet_cfg) if active_cache is not None else None
            cached_pair = active_cache.get(c_key) if (active_cache is not None and c_key is not None) else None
            if cached_pair is not None:
                m_start, est = cached_pair
            else:
                m_start = get_mission_start(db, m, fleet_cfg=fleet_cfg, energy_cfg=energy_cfg)
                est = estimate(
                    route,
                    start_battery_pct=m_start.battery_pct,
                    start_pos=m_start.pos,
                    cfg=energy_cfg,
                    extra_survey_dwell_s=m_start.extra_survey_dwell_s,
                    max_survey_waypoints_per_stop=m_start.survey_frames,
                )
                if active_cache is not None and c_key is not None:
                    active_cache[c_key] = (m_start, est)
            m_end = started_utc + sim_delta(est.duration_s, energy_cfg)
            if m_end <= t_now:
                ready_missions.append((m_end, m))
        ready_missions.sort(key=lambda pair: (pair[0], pair[1].id))
        earliest_m_end, earliest_m = ready_missions[0] if ready_missions else (None, None)

        queued = [t for t in list_pending_tasks(db) if _utc(t.queued_at) <= t_now]
        avail_times: list[datetime] = []
        if queued:
            probe_t = min(_utc(t.queued_at) for t in queued)
            for drone in get_fleet_state(db, probe_t, fleet_cfg=fleet_cfg, energy_cfg=energy_cfg):
                if (
                    drone.status in (DroneStatus.returning, DroneStatus.swapping)
                    and drone.available_at <= t_now
                    and (earliest_m_end is None or drone.available_at < earliest_m_end)
                ):
                    avail_times.append(drone.available_at)

        allocated_before_mission = False
        for avail_t in sorted(set(avail_times)):
            dispatched_here = _allocate_at(
                db,
                avail_t,
                fleet_cfg,
                energy_cfg,
                allocator=allocator,
                allocator_obj=allocator_obj,
                gateway=gateway,
                sim_origin=sim_origin,
            )
            if dispatched_here:
                dispatched.extend(dispatched_here)
                allocated_before_mission = True
                break
        if allocated_before_mission:
            continue

        if earliest_m_end is not None and earliest_m is not None:
            edge_reason = _pop_edge_failure(db, earliest_m.id)
            if edge_reason is not None:
                _fail_mission_edge(
                    db,
                    earliest_m,
                    earliest_m_end,
                    edge_reason,
                    fleet_cfg,
                    energy_cfg,
                    gateway=gateway,
                    sim_origin=sim_origin,
                )
            else:
                # Episodes with a modeled gateway must stay independent of a configured Pi worker.
                complete_mission_hil_or_sync(db, earliest_m, earliest_m_end, use_hil=gateway is None)
                if earliest_m.state in FLYING_STATES:
                    # Another request holds this mission's Pi orbit. Stop here so later events keep their order;
                    # the next tick continues once that request has completed the mission.
                    break
                _complete_mission_tasks(db, earliest_m)
            dispatched.extend(
                _allocate_at(
                    db,
                    earliest_m_end,
                    fleet_cfg,
                    energy_cfg,
                    allocator=allocator,
                    allocator_obj=allocator_obj,
                    gateway=gateway,
                    sim_origin=sim_origin,
                )
            )
            continue

        dispatched.extend(
            _allocate_at(
                db,
                t_now,
                fleet_cfg,
                energy_cfg,
                allocator=allocator,
                allocator_obj=allocator_obj,
                gateway=gateway,
                sim_origin=sim_origin,
            )
        )
        break

    db.commit()
    return dispatched


@_locked
def enqueue_report(
    db: Session,
    report_or_id: Report | int,
    now: datetime | None = None,
    *,
    auto_dispatch: bool = True,
    allocator: str | None = None,
    allocator_obj: Allocator | None = None,
    gateway: GatewayQueueSimulator | None = None,
    sim_origin: datetime | None = None,
    fleet_cfg: FleetConfig = FLEET,
    energy_cfg: EnergyConfig = ENERGY,
) -> InspectionTask:
    """Turn a confirmed report into a queued task (merging into an open task within `report_merge_radius_m`)."""
    report = report_or_id if isinstance(report_or_id, Report) else get_or_404(db, Report, report_or_id, "Report")
    if report.status in (ReportStatus.no_damage, ReportStatus.rejected):
        raise conflict(f"Report {report.id} is {report.status.value} and cannot be queued")

    dist_from_base = haversine_m((fleet_cfg.base_lat, fleet_cfg.base_lon), (report.lat, report.lon))
    if dist_from_base > fleet_cfg.service_radius_m + fleet_cfg.area_epsilon_m:
        raise OutOfServiceAreaError(
            f"Target ({report.lat:.5f}, {report.lon:.5f}) is {dist_from_base:.0f} m from base, "
            f"outside the {fleet_cfg.service_radius_m:.0f} m service area"
        )

    existing = get_task_for_report(db, report.id)
    if existing is not None:
        return existing

    open_tasks = [t for t in list_tasks(db) if t.status in (*_PENDING, TaskStatus.dispatched)]
    nearby: list[tuple[float, InspectionTask]] = []
    for t in open_tasks:
        d = haversine_m((t.lat, t.lon), (report.lat, report.lon))
        if d <= fleet_cfg.report_merge_radius_m:
            nearby.append((d, t))
    if nearby:
        nearby.sort(key=lambda pair: (pair[0], pair[1].created_at, pair[1].task_id))
        target_task = nearby[0][1]
        if report.id not in target_task.report_ids:
            target_task.report_ids.append(report.id)
        target_task.priority = max(target_task.priority, report_priority(report))
        if target_task.status == TaskStatus.dispatched:
            report.status = ReportStatus.uav_dispatched
        save_task(db, target_task, commit=True)
        return target_task

    t_now = _utc(now or now_utc())
    task = InspectionTask(
        task_id=report.id,
        lat=report.lat,
        lon=report.lon,
        status=TaskStatus.queued,
        created_at=t_now,
        queued_at=t_now,
        report_ids=[report.id],
        priority=report_priority(report),
    )
    save_task(db, task, commit=not auto_dispatch)
    if auto_dispatch:
        dispatch_tick(
            db,
            t_now,
            allocator=allocator,
            allocator_obj=allocator_obj,
            gateway=gateway,
            sim_origin=sim_origin,
            fleet_cfg=fleet_cfg,
            energy_cfg=energy_cfg,
        )
        return get_task(db, task.task_id) or task
    return task


@_locked
def cancel_task(
    db: Session,
    task_or_report_id: int,
    reason: str = "Cancelled by monitor",
) -> InspectionTask:
    """Monitor override: cancel a queued inspection task and close its reports as rejected."""
    task = get_task(db, task_or_report_id) or get_task_for_report(db, task_or_report_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"Inspection task {task_or_report_id} not found")
    if task.status not in _PENDING:
        raise conflict(f"Task {task.task_id} is {task.status.value}; only a queued or held task can be cancelled")
    task.status = TaskStatus.cancelled
    task.decided_by = "monitor"
    task.failure_reason = reason
    _clear_hold(task)
    save_task(db, task)
    _sync_task_report_statuses(db, task, ReportStatus.rejected, review_note=reason)
    db.commit()
    return task


@_locked
def recall_mission(
    db: Session,
    mission_id: int,
    reason: str = "Recalled by monitor",
    now: datetime | None = None,
    *,
    allocator_obj: Allocator | None = None,
    gateway: GatewayQueueSimulator | None = None,
    sim_origin: datetime | None = None,
    fleet_cfg: FleetConfig = FLEET,
    energy_cfg: EnergyConfig = ENERGY,
    code: str = "monitor_recall",
    action: str = "recall",
) -> Mission:
    """Recall a flying drone, return it to base, and requeue/reassign its task (S7).

    Called by the monitor (default) and by `safety.mid_flight_check` (`code` = the weather reason)."""
    t_now = _utc(now or now_utc())
    mission = get_or_404(db, Mission, mission_id, "Mission")
    if mission.state not in FLYING_STATES or mission.started_at is None:
        raise conflict(f"Mission {mission_id} is {mission.state.value}; only a flying mission can be recalled")

    m_start = get_mission_start(db, mission, fleet_cfg=fleet_cfg, energy_cfg=energy_cfg)
    est = estimate(
        mission.flight_plan.route,
        start_battery_pct=m_start.battery_pct,
        start_pos=m_start.pos,
        cfg=energy_cfg,
        **_live_flight_kwargs(m_start, gateway),
    )
    elapsed_s = max(0.0, sim_elapsed_s(_utc(mission.started_at), t_now, energy_cfg))
    if elapsed_s >= est.duration_s - energy_cfg.time_epsilon_s:
        raise conflict(f"Mission {mission_id} has already finished flying")

    base = (fleet_cfg.base_lat, fleet_cfg.base_lon, fleet_cfg.base_alt_m)
    sample = telemetry_at(
        mission.flight_plan.route,
        elapsed_s,
        mission.flight_plan.drone_id,
        base,
        start_battery_pct=m_start.battery_pct,
        start_pos=m_start.pos,
        energy_cfg=energy_cfg,
        **_live_flight_kwargs(m_start, gateway),
    )
    record_mission_end(
        db,
        mission,
        MissionEnd(sample["lat"], sample["lon"], sample["altitude_m"], sample["battery_pct"], recalled=True),
    )
    mission.state = MissionState.failed
    mission.finished_at = t_now
    mission.flight_plan.decision_reason = reason
    log_decision(
        db,
        action,
        code,
        f"{mission.flight_plan.drone_id} recalled: {reason}",
        at=t_now,
        drone_id=mission.flight_plan.drone_id,
        report_id=mission.report_id,
    )

    requeued = _requeue_mission_task(
        db, mission, t_now, decided_by="monitor" if code == "monitor_recall" else "system", reason=reason
    )
    if gateway is not None:
        after_s = max(0.0, sim_elapsed_s(_utc(sim_origin), _utc(t_now), energy_cfg)) if sim_origin is not None else 0.0
        for t in requeued:
            gateway.cancel_task_reservations(f"task-{t.task_id}", after_s=after_s)
    dispatch_tick(
        db,
        t_now,
        allocator_obj=allocator_obj,
        gateway=gateway,
        sim_origin=sim_origin,
        fleet_cfg=fleet_cfg,
        energy_cfg=energy_cfg,
        weather_check=False,
    )
    db.commit()
    db.refresh(mission)
    return mission
