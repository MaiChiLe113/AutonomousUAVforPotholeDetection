"""Paper evaluation engine: Offline MILP lower bound (HiGHS) and closed-loop CTA-Dispatch episode runner."""

from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import lil_matrix
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.models import FLYING_STATES, Mission, Report, ReportStatus
from app.services.allocators import (
    Allocator,
    AuctionAllocator,
    BaselineAllocator,
    CTADispatchAllocator,
    InsertionAllocator,
    _total_battery_used,
    count_battery_swaps,
    target_arrival_times_s,
    transit_to_target_s,
)
from app.services.dispatcher import (
    TaskStatus,
    dispatch_tick,
    enqueue_report,
    get_plan_reports,
    list_survey_executions,
    list_tasks,
    recall_mission,
    set_mission_edge_failure,
)
from app.services.fleet import get_mission_start, set_drone_offline
from app.services.safety import set_weather_override
from config import ENERGY, FLEET, MOCK, THERMAL_EDGE, UAV, EnergyConfig, FleetConfig, ThermalEdgeConfig
from edge.thermal_model import GatewayQueueSimulator, ThermalParams, VisionCalibration
from sim.energy import haversine_m, phase_drain_pct_per_s, phase_speed_mps
from sim.urban_map import generate_urban_arrivals


# ---------------------------------------------------------------------------
# Offline Clairvoyant MILP Lower Bound (scipy.optimize.milp / HiGHS)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class MILPResult:
    mean_wait_s: float
    worst_wait_s: float
    lower_bound_mean_wait_s: float
    battery_used_pct: float
    solve_time_s: float
    feasible: bool
    status_msg: str


def solve_offline_milp(
    arrivals: list[tuple[float, float, float]],
    *,
    n_drones: int = 3,
    fleet_cfg: FleetConfig = FLEET,
    energy_cfg: EnergyConfig | None = None,
    survey_dwell_s: float = 0.0,
    survey_frames: int = MOCK.survey_points,
    time_limit_s: float = 10.0,
) -> MILPResult:
    """Solve offline arrival-hindsight Multi-UAV Energy-Constrained VRP via HiGHS MILP.

    Variables (2-index homogeneous depot-0 formulation):
      - x_{i,j} in {0, 1} for i != j in {0..M}: arc traversed from node i to node j
      - s_j >= a_j (j=1..M): arrival time at target j (start of survey)
      - e_j in [0, 100 - reserve_pct]: cumulative sortie battery used upon finishing target j
      - w_max >= 0: auxiliary worst-case wait time (for reporting)

    Minimizes mean arrival wait (1/M) * sum(s_j - a_j) + 1e-4 * sum(battery_arc * x_{i,j})
    subject to exact causal release times, subtour elimination, fleet size <= n_drones sorties,
    and per-sortie RTH battery reserve.
    """
    t0 = time.perf_counter()
    ecfg = replace(energy_cfg or replace(ENERGY, power_model="multirotor"), time_scale=1.0)
    m = len(arrivals)
    if m == 0:
        return MILPResult(0.0, 0.0, 0.0, 0.0, 0.0, True, "empty")

    base = (fleet_cfg.base_lat, fleet_cfg.base_lon)
    coords = [base] + [(lat, lon) for _, lat, lon in arrivals]
    rel_times = [0.0] + [float(off) for off, _, _ in arrivals]

    alt = UAV.default_altitude_m
    climb_s = alt / phase_speed_mps("climb", ecfg)
    descent_s = alt / phase_speed_mps("descent", ecfg)
    cruise_v = phase_speed_mps("outbound", ecfg)
    survey_v = phase_speed_mps("survey", ecfg)

    # Approximate single-stop survey orbit length for `survey_frames` points on a 25 m radius circle.
    chord_m = 2.0 * UAV.survey_radius_m * math.sin(math.pi / max(1, MOCK.survey_points))
    orbit_len_m = UAV.survey_radius_m + max(0, survey_frames - 1) * chord_m
    survey_flight_s = orbit_len_m / survey_v
    survey_total_s = survey_flight_s + survey_dwell_s

    climb_bat = climb_s * phase_drain_pct_per_s("climb", ecfg)
    descent_bat = descent_s * phase_drain_pct_per_s("descent", ecfg)
    cruise_drain = phase_drain_pct_per_s("outbound", ecfg)
    survey_bat = survey_flight_s * phase_drain_pct_per_s("survey", ecfg) + survey_dwell_s * phase_drain_pct_per_s(
        "hover", ecfg
    )

    arcs: list[tuple[int, int]] = [(i, j) for i in range(m + 1) for j in range(m + 1) if i != j]
    arc_idx = {arc: k for k, arc in enumerate(arcs)}
    n_arcs = len(arcs)
    n_vars = n_arcs + 2 * m  # [x_arcs, s_1..s_m, e_1..e_m]

    def s_var(j: int) -> int:
        return n_arcs + (j - 1)

    def e_var(j: int) -> int:
        return n_arcs + m + (j - 1)

    arc_time = {}
    arc_bat = {}
    for i, j in arcs:
        d_m = haversine_m(coords[i], coords[j])
        fly_s = d_m / cruise_v
        if i == 0:
            arc_time[(i, j)] = climb_s + fly_s
            arc_bat[(i, j)] = climb_bat + fly_s * cruise_drain
        elif j == 0:
            arc_time[(i, j)] = fly_s + descent_s
            arc_bat[(i, j)] = fly_s * cruise_drain + descent_bat
        else:
            arc_time[(i, j)] = fly_s
            arc_bat[(i, j)] = fly_s * cruise_drain

    # Objective: minimize sum(s_j)/m + tiny battery tie-break (constant -sum(a_j)/m added after solve).
    c = np.zeros(n_vars, dtype=float)
    for (i, j), k in arc_idx.items():
        c[k] = 1e-4 * arc_bat[(i, j)]
    for j in range(1, m + 1):
        c[s_var(j)] = 1.0 / m

    integrality = np.zeros(n_vars, dtype=int)
    integrality[:n_arcs] = 1

    max_time = max(rel_times) + (m + 2) * (4000.0 / cruise_v + survey_total_s + climb_s)
    usable_bat = ecfg.full_battery_pct - ecfg.reserve_pct

    lb = np.zeros(n_vars, dtype=float)
    ub = np.ones(n_vars, dtype=float)
    for j in range(1, m + 1):
        # Causal lower bound: drone cannot arrive before task arrival + minimum possible transit from nearest point.
        lb[s_var(j)] = rel_times[j]
        ub[s_var(j)] = max_time
        lb[e_var(j)] = survey_bat
        ub[e_var(j)] = max(survey_bat, usable_bat - arc_bat[(j, 0)])

    # Build sparse linear constraints.
    rows: list[tuple[dict[int, float], float, float]] = []

    # 1. Degree constraints: each task visited once (in-degree = 1, out-degree = 1).
    for j in range(1, m + 1):
        rows.append(({arc_idx[(i, j)]: 1.0 for i in range(m + 1) if i != j}, 1.0, 1.0))
        rows.append(({arc_idx[(j, k)]: 1.0 for k in range(m + 1) if k != j}, 1.0, 1.0))

    # 2. Fleet sortie cap at depot 0 (1..n_drones departures, equal returns).
    rows.append(({arc_idx[(0, j)]: 1.0 for j in range(1, m + 1)}, 1.0, float(n_drones)))
    dep_bal = {arc_idx[(0, j)]: 1.0 for j in range(1, m + 1)}
    for i in range(1, m + 1):
        dep_bal[arc_idx[(i, 0)]] = -1.0
    rows.append((dep_bal, 0.0, 0.0))

    # 3. Causal arrival-time constraints (MTZ).
    big_t = max_time
    for j in range(1, m + 1):
        # If dispatched from base 0: s_j >= (rel_times[j] + arc_time[(0, j)]) * x_{0,j}
        # -> s_j - (rel_times[j] + arc_time[(0, j)]) * x_{0,j} >= 0
        min_base_arr = rel_times[j] + arc_time[(0, j)]
        rows.append(({s_var(j): 1.0, arc_idx[(0, j)]: -min_base_arr}, 0.0, np.inf))
    for i in range(1, m + 1):
        for j in range(1, m + 1):
            if i == j:
                continue
            # s_j >= s_i + survey_total_s + arc_time[(i, j)] - big_t * (1 - x_{i,j})
            # -> s_j - s_i - big_t * x_{i,j} >= survey_total_s + arc_time[(i, j)] - big_t
            rhs = survey_total_s + arc_time[(i, j)] - big_t
            rows.append(({s_var(j): 1.0, s_var(i): -1.0, arc_idx[(i, j)]: -big_t}, rhs, np.inf))

    # 4. Cumulative sortie battery constraints (MTZ).
    big_b = 120.0
    for j in range(1, m + 1):
        req0 = arc_bat[(0, j)] + survey_bat
        rows.append(({e_var(j): 1.0, arc_idx[(0, j)]: -big_b}, req0 - big_b, np.inf))
    for i in range(1, m + 1):
        for j in range(1, m + 1):
            if i == j:
                continue
            req = arc_bat[(i, j)] + survey_bat
            rows.append(({e_var(j): 1.0, e_var(i): -1.0, arc_idx[(i, j)]: -big_b}, req - big_b, np.inf))

    mat = lil_matrix((len(rows), n_vars), dtype=float)
    c_lb = np.empty(len(rows), dtype=float)
    c_ub = np.empty(len(rows), dtype=float)
    for r_idx, (coeffs, low, high) in enumerate(rows):
        for col, val in coeffs.items():
            mat[r_idx, col] = val
        c_lb[r_idx] = low
        c_ub[r_idx] = high

    res = milp(
        c=c,
        integrality=integrality,
        bounds=Bounds(lb, ub),
        constraints=LinearConstraint(mat.tocsc(), c_lb, c_ub),
        options={"time_limit": time_limit_s, "mip_rel_gap": 0.0},
    )
    elapsed = round(time.perf_counter() - t0, 3)

    if res.x is None:
        return MILPResult(0.0, 0.0, 0.0, 0.0, elapsed, False, str(res.message))

    # Match `run_paper_episode` wait definition: task completion time (arrival + survey_dwell_s) - release time.
    waits = [max(0.0, float(res.x[s_var(j)]) + survey_dwell_s - rel_times[j]) for j in range(1, m + 1)]
    mean_wait = round(sum(waits) / len(waits), 2)
    worst_wait = round(max(waits), 2)
    bat_used = (
        sum(arc_bat[arc] * float(res.x[k]) for arc, k in arc_idx.items() if float(res.x[k]) > 0.5)
        + m * survey_bat
    )

    const_rel = sum(rel_times[1:]) / m
    dual_obj = getattr(res, "mip_dual_bound", None)
    if dual_obj is not None and math.isfinite(float(dual_obj)):
        lb_wait = max(0.0, round(float(dual_obj) - const_rel + survey_dwell_s, 2))
    else:
        lb_wait = mean_wait

    return MILPResult(
        mean_wait_s=mean_wait,
        worst_wait_s=worst_wait,
        lower_bound_mean_wait_s=lb_wait,
        battery_used_pct=round(bat_used, 2),
        solve_time_s=elapsed,
        feasible=True,
        status_msg=str(res.message),
    )


# ---------------------------------------------------------------------------
# Closed-Loop Paper Policies & Seeded Episode Runner
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PaperPolicySpec:
    policy_id: str
    allocator_kind: str  # "baseline" | "auction" | "insertion" | "cta"
    fixed_imgsz: int | None
    use_thermal_gov: bool
    use_early_exit: bool
    use_swap_pricing: bool
    use_queue_stagger: bool
    use_dwell_forecast: bool = True
    use_thread_cap: bool = True
    allow_splice: bool = False
    allow_batching: bool = False
    is_ablation: bool = False
    use_queue_gov: bool | None = None
    zero_bid_weights: bool = False


PAPER_POLICIES: tuple[PaperPolicySpec, ...] = (
    PaperPolicySpec("FIFO-Idle", "baseline", 640, False, False, False, False, False, False),
    PaperPolicySpec("SSI-Auction", "auction", 640, False, False, False, False, False, False),
    PaperPolicySpec("SSI-Auction+EE", "auction", 640, False, True, False, False, False, False),
    PaperPolicySpec("SSI-Auction+EE+GW", "auction", None, True, True, False, False, False, True),
    PaperPolicySpec(
        "Insertion-640", "cta", 640, False, False, False, False, False, False, allow_splice=True, allow_batching=True
    ),
    PaperPolicySpec(
        "Insertion-640+EE",
        "cta",
        640,
        False,
        True,
        False,
        False,
        False,
        False,
        allow_splice=True,
        allow_batching=True,
    ),
    PaperPolicySpec(
        "Insertion+EE+GW",
        "cta",
        None,
        True,
        True,
        False,
        False,
        False,
        True,
        allow_splice=True,
        allow_batching=True,
    ),
    PaperPolicySpec(
        "Insertion-320", "cta", 320, False, False, False, False, False, False, allow_splice=True, allow_batching=True
    ),
    PaperPolicySpec("CTA-Dispatch", "cta", None, True, True, True, True, True, True),
    # Ablations of CTA-Dispatch (gateway triggers & dispatch scoring):
    PaperPolicySpec(
        "CTA-NoAdaptiveRes", "cta", 640, False, True, True, True, True, False, is_ablation=True, use_queue_gov=False
    ),
    PaperPolicySpec(
        "CTA-NoThermalTrig", "cta", None, False, True, True, True, True, False, is_ablation=True, use_queue_gov=True
    ),
    PaperPolicySpec(
        "CTA-NoQueueTrig", "cta", None, True, True, True, True, True, True, is_ablation=True, use_queue_gov=False
    ),
    PaperPolicySpec("CTA-NoEarlyExit", "cta", None, True, False, True, True, True, True, is_ablation=True),
    PaperPolicySpec("CTA-NoSwapPricing", "cta", None, True, True, False, True, True, True, is_ablation=True),
    PaperPolicySpec("CTA-NoQueueStagger", "cta", None, True, True, True, False, True, True, is_ablation=True),
    PaperPolicySpec("CTA-No2ThreadCap", "cta", None, True, True, True, True, True, False, is_ablation=True),
    PaperPolicySpec(
        "CTA-ZeroBid",
        "cta",
        None,
        True,
        True,
        False,
        False,
        False,
        True,
        is_ablation=True,
        zero_bid_weights=True,
    ),
)


def build_policy_allocator(spec: PaperPolicySpec, thermal_cfg: ThermalEdgeConfig = THERMAL_EDGE) -> Allocator:
    if spec.allocator_kind == "baseline":
        return BaselineAllocator()
    if spec.allocator_kind == "auction":
        return AuctionAllocator()
    if spec.allocator_kind == "insertion":
        return InsertionAllocator()
    if spec.allocator_kind == "cta":
        return CTADispatchAllocator(
            use_thermal_gov=spec.use_thermal_gov,
            use_early_exit=spec.use_early_exit,
            use_swap_pricing=spec.use_swap_pricing,
            use_queue_stagger=spec.use_queue_stagger,
            use_dwell_forecast=spec.use_dwell_forecast,
            allow_splice=spec.allow_splice,
            allow_batching=spec.allow_batching,
            thermal_cfg=thermal_cfg,
        )
    raise ValueError(f"Unknown allocator_kind: {spec.allocator_kind}")


@dataclass(frozen=True)
class PaperEpisodeResult:
    workload: str
    policy: str
    seed: int
    drones: int
    downlink_ms: float
    tasks_total: int
    tasks_served: int
    tasks_left: int
    mean_wait_s: float
    p95_wait_s: float
    worst_wait_s: float
    battery_used_pct: float
    battery_swaps: int
    mean_edge_latency_ms: float
    p95_edge_latency_ms: float
    mean_queue_wait_s: float
    peak_temp_c: float
    throttled_pct: float
    mean_frames_per_stop: float
    early_exit_rate: float
    share_320_pct: float
    precision: float
    recall: float
    fpr: float
    confirmation_f1: float


def _percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(q * len(ordered)) - 1))
    return round(ordered[idx], 2)


def run_paper_episode(
    spec: PaperPolicySpec,
    *,
    workload: str = "osm_clustered_storm",
    seed: int = 100,
    n_reports: int = 18,
    span_s: float = 180.0,
    interval_s: float | None = None,
    n_drones: int = 3,
    thermal_params: ThermalParams | None = None,
    vision_cal: VisionCalibration | None = None,
    fleet_cfg: FleetConfig = FLEET,
    energy_cfg: EnergyConfig | None = None,
    thermal_cfg: ThermalEdgeConfig = THERMAL_EDGE,
    downlink_ms: float | None = None,
    t_ambient_c: float | None = None,
    inject_fault: str | None = None,  # None | "s7_recall" | "s8_edge_fail" | "s10_offline"
    return_details: bool = False,
    report_arrivals: list[tuple[float, float, float]] | None = None,
) -> PaperEpisodeResult | tuple[PaperEpisodeResult, dict[str, Any]]:
    """Run a closed-loop episode with a seeded workload or an explicit (seconds, lat, lon) schedule."""
    # The episode clock is already simulated seconds, so the demo SIM_TIME_SCALE must not apply here.
    base_energy = replace(energy_cfg or replace(ENERGY, power_model="multirotor"), time_scale=1.0)
    if downlink_ms is not None:
        base_energy = replace(base_energy, downlink_latency_ms=downlink_ms)
    params = thermal_params or ThermalParams(downlink_s=base_energy.downlink_latency_ms / 1000.0)
    if downlink_ms is not None:
        params = replace(params, downlink_s=downlink_ms / 1000.0)
    if t_ambient_c is not None:
        params = replace(params, t_ambient_c=float(t_ambient_c))
    eff_thermal_cfg = (
        replace(
            thermal_cfg,
            insertion_cost_weight=0.0,
            virtual_overlap_weight=0.0,
            queue_stagger_weight=0.0,
            thermal_penalty_s_per_c=0.0,
            swap_cliff_weight=0.0,
        )
        if spec.zero_bid_weights
        else thermal_cfg
    )

    drone_ids = tuple(f"sim-uav-{i + 1}" for i in range(n_drones))
    active_fleet = replace(fleet_cfg, drone_ids=drone_ids, allocator=spec.allocator_kind)
    if report_arrivals is None:
        arrivals = generate_urban_arrivals(
            workload=workload,
            seed=seed,
            n_reports=n_reports,
            span_s=span_s,
            interval_s=interval_s,
            fleet_cfg=active_fleet,
        )
    else:
        arrivals = sorted(report_arrivals, key=lambda arrival: arrival[0])

    gateway = GatewayQueueSimulator(
        params=params,
        vision=vision_cal or VisionCalibration(),
        fixed_imgsz=spec.fixed_imgsz,
        use_thermal_gov=spec.use_thermal_gov,
        use_queue_gov=spec.use_queue_gov,
        use_early_exit=spec.use_early_exit,
        use_thread_cap=spec.use_thread_cap,
        seed=seed,
        energy_cfg=base_energy,
        thermal_cfg=eff_thermal_cfg,
    )
    alloc_obj = build_policy_allocator(spec, eff_thermal_cfg)

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    local = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    t0 = datetime(2026, 11, 22, 10, 0, tzinfo=UTC)

    fault_triggered = False
    horizon_s = 14_400.0
    step_s = 15.0

    with local() as db:
        db.info["fast_sim"] = True
        set_weather_override(db, 0.0)  # episodes compare dispatch policies, not weather (as run_scenario)
        arrival_idx = 0
        cursor_s = 0.0
        last_arr_tick_s = -1.0
        while cursor_s <= horizon_s:
            while arrival_idx < len(arrivals) and arrivals[arrival_idx][0] <= cursor_s + 1e-9:
                off_s, lat, lon = arrivals[arrival_idx]
                t_arr = t0 + timedelta(seconds=off_s)
                report = Report(
                    lat=lat,
                    lon=lon,
                    photo_path="seed/pothole-1.jpg",
                    status=ReportStatus.under_review,
                    created_at=t_arr,
                    updated_at=t_arr,
                )
                db.add(report)
                db.commit()
                db.refresh(report)
                enqueue_report(
                    db,
                    report,
                    now=t_arr,
                    allocator_obj=alloc_obj,
                    gateway=gateway,
                    sim_origin=t0,
                    fleet_cfg=active_fleet,
                    energy_cfg=base_energy,
                )
                last_arr_tick_s = off_s
                arrival_idx += 1

            t_cur = t0 + timedelta(seconds=cursor_s)
            if inject_fault and not fault_triggered and cursor_s >= 60.0:
                flying = list(db.scalars(select(Mission).where(Mission.state.in_(FLYING_STATES))).all())
                if flying:
                    fault_triggered = True
                    if inject_fault == "s7_recall":
                        try:
                            recall_mission(
                                db,
                                flying[0].id,
                                reason="Simulated monitor recall",
                                now=t_cur,
                                allocator_obj=alloc_obj,
                                gateway=gateway,
                                sim_origin=t0,
                                fleet_cfg=active_fleet,
                                energy_cfg=base_energy,
                            )
                        except Exception:
                            pass
                    elif inject_fault == "s8_edge_fail":
                        set_mission_edge_failure(db, flying[0].id, "Simulated Pi timeout")
                    elif inject_fault == "s10_offline" and n_drones >= 2:
                        set_drone_offline(db, drone_ids[-1], True)

            if abs(cursor_s - last_arr_tick_s) > 1e-6 or arrival_idx >= len(arrivals):
                dispatch_tick(
                    db,
                    now=t_cur,
                    allocator_obj=alloc_obj,
                    gateway=gateway,
                    sim_origin=t0,
                    fleet_cfg=active_fleet,
                    energy_cfg=base_energy,
                )

            if arrival_idx >= len(arrivals):
                tasks = list_tasks(db)
                flying = list(db.scalars(select(Mission).where(Mission.state.in_(FLYING_STATES))).all())
                if not flying and all(t.status != TaskStatus.queued for t in tasks):
                    break
                # After all arrivals are ingested, advance in 600 s jumps (dispatch_tick resolves all inner events).
                cursor_s += 600.0
            else:
                next_arr = arrivals[arrival_idx][0]
                cursor_s = min(next_arr, cursor_s + step_s) if next_arr > cursor_s else cursor_s + step_s

        tasks = list_tasks(db)
        served = [t for t in tasks if t.status == TaskStatus.completed and t.mission_id is not None]
        left = [t for t in tasks if t.status in (TaskStatus.queued, TaskStatus.dispatched, TaskStatus.flagged)]
        exec_map = list_survey_executions(db)

        waits: list[float] = []
        for task in served:
            m = db.get(Mission, task.mission_id)
            if m is None or m.started_at is None:
                continue
            m_start = get_mission_start(db, m, fleet_cfg=active_fleet, energy_cfg=base_energy)
            arrivals_for_m = target_arrival_times_s(
                m.flight_plan.route,
                start_pos=m_start.pos,
                start_battery_pct=m_start.battery_pct,
                energy_cfg=base_energy,
            )
            if arrivals_for_m:
                _, transit_s = min(arrivals_for_m, key=lambda item: haversine_m(item[0], (task.lat, task.lon)))
            else:
                transit_s = transit_to_target_s(
                    m.flight_plan.route,
                    start_pos=m_start.pos,
                    start_battery_pct=m_start.battery_pct,
                    energy_cfg=base_energy,
                )
            dwell_here = float(exec_map.get(task.task_id, {}).get("total_dwell_s", 0.0))
            done_t = m.started_at.replace(tzinfo=UTC) + timedelta(seconds=transit_s + dwell_here)
            waits.append(max(0.0, (done_t - task.created_at.replace(tzinfo=UTC)).total_seconds()))

        bat_used = _total_battery_used(db, active_fleet, base_energy)
        swaps = count_battery_swaps(db, active_fleet, base_energy)

        # Confirmation quality against deterministic per-stop ground truth.
        tp = fp = fn = tn = 0
        frames_list: list[int] = []
        early_exits = 0
        q_waits: list[float] = []
        for rec in exec_map.values():
            gt = bool(rec["ground_truth_positive"])
            pred = bool(rec["confirmed"])
            if gt and pred:
                tp += 1
            elif (not gt) and pred:
                fp += 1
            elif gt and (not pred):
                fn += 1
            else:
                tn += 1
            frames_list.append(int(rec["frames_used"]))
            if rec.get("early_exited"):
                early_exits += 1
            q_waits.append(float(rec.get("queue_wait_s", 0.0)))

        prec = round(tp / (tp + fp), 4) if (tp + fp) > 0 else 1.0
        rec_score = round(tp / (tp + fn), 4) if (tp + fn) > 0 else 1.0
        fpr_score = round(fp / (fp + tn), 4) if (fp + tn) > 0 else 0.0
        f1 = round(2 * prec * rec_score / (prec + rec_score), 4) if (prec + rec_score) > 0 else 0.0

        mean_lat_ms = round(sum(gateway.latencies_ms) / len(gateway.latencies_ms), 2) if gateway.latencies_ms else 0.0
        p95_lat_ms = _percentile(gateway.latencies_ms, 0.95)
        throttled_pct = (
            round(100.0 * gateway.throttled_time_s / gateway.total_service_s, 2) if gateway.total_service_s > 0 else 0.0
        )
        share_320 = round(100.0 * gateway.frames_320 / gateway.total_frames, 2) if gateway.total_frames > 0 else 0.0

        mission_routes = []
        if return_details:
            for mission in db.scalars(select(Mission).order_by(Mission.id.asc())):
                start = get_mission_start(db, mission, fleet_cfg=active_fleet, energy_cfg=base_energy)
                started_at = mission.started_at
                finished_at = mission.finished_at
                mission_routes.append(
                    {
                        "mission_id": mission.id,
                        "drone_id": mission.flight_plan.drone_id,
                        "route": mission.flight_plan.route,
                        "report_ids": get_plan_reports(db, mission.flight_plan_id) or [mission.report_id],
                        "dispatch_s": (started_at.replace(tzinfo=UTC) - t0).total_seconds() if started_at else None,
                        "finished_s": (finished_at.replace(tzinfo=UTC) - t0).total_seconds() if finished_at else None,
                        "start": asdict(start),
                    }
                )

    ep = PaperEpisodeResult(
        workload=workload,
        policy=spec.policy_id,
        seed=seed,
        drones=n_drones,
        downlink_ms=round(base_energy.downlink_latency_ms, 1),
        tasks_total=len(tasks),
        tasks_served=len(served),
        tasks_left=len(left),
        mean_wait_s=round(sum(waits) / len(waits), 2) if waits else 0.0,
        p95_wait_s=_percentile(waits, 0.95),
        worst_wait_s=round(max(waits), 2) if waits else 0.0,
        battery_used_pct=bat_used,
        battery_swaps=swaps,
        mean_edge_latency_ms=mean_lat_ms,
        p95_edge_latency_ms=p95_lat_ms,
        mean_queue_wait_s=round(sum(q_waits) / len(q_waits), 2) if q_waits else 0.0,
        peak_temp_c=round(gateway.peak_temp_c, 2),
        throttled_pct=throttled_pct,
        mean_frames_per_stop=round(sum(frames_list) / len(frames_list), 2) if frames_list else 0.0,
        early_exit_rate=round(100.0 * early_exits / len(frames_list), 2) if frames_list else 0.0,
        share_320_pct=share_320,
        precision=prec,
        recall=rec_score,
        fpr=fpr_score,
        confirmation_f1=f1,
    )
    if return_details:
        return ep, {
            "gateway_trace": gateway.trace,
            "mission_routes": mission_routes,
            "arrivals": arrivals,
        }
    return ep
