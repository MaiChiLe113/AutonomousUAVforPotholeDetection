"""Task allocators (baseline vs lowest-arrival-time auction) and seeded scenario runner (docs/fleet-plan.md §7)."""

from __future__ import annotations

import random
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.db import Base
from app.models import FLYING_STATES, Mission, Report, ReportStatus
from app.services.fleet import (
    DroneState,
    DroneStatus,
    get_mission_end,
    get_mission_start,
)
from app.services.flight_planner import FlightPlanner, OutOfServiceAreaError, extract_route_targets
from app.services.safety import LaunchPoint, SafetyGate
from app.services.simclock import sim_delta, sim_elapsed_s
from config import (
    ENERGY,
    FLEET,
    SCENARIOS,
    THERMAL_EDGE,
    EnergyConfig,
    FleetConfig,
    ScenarioConfig,
    ThermalEdgeConfig,
)
from sim.energy import destination, estimate, haversine_m, phase_drain_pct_per_s
from sim.mock_flight import telemetry_at

if TYPE_CHECKING:
    from app.services.dispatcher import InspectionTask
    from edge.thermal_model import GatewayQueueSimulator

_BASE_EPS_M = 1.0
_GROUND_ALT_EPS_M = 0.1


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _task_order(task: InspectionTask) -> tuple[int, datetime, int]:
    """Highest priority first, then oldest, then task id."""
    return (-task.priority, _utc(task.created_at), task.task_id)


def _at_base_ground(pt: tuple[float, float, float], base: tuple[float, float, float]) -> bool:
    return haversine_m(pt[:2], base[:2]) <= _BASE_EPS_M and pt[2] <= _GROUND_ALT_EPS_M


def _return_route(pos: tuple[float, float, float], base: tuple[float, float, float]) -> list[dict]:
    cruise_alt = max(pos[2], 30.0)
    return [
        {"lat": base[0], "lon": base[1], "alt": cruise_alt, "action": "fly"},
        {"lat": base[0], "lon": base[1], "alt": base[2], "action": "land"},
    ]


def transit_to_target_s(
    route: list[dict],
    *,
    start_pos: tuple[float, float, float],
    start_battery_pct: float,
    energy_cfg: EnergyConfig = ENERGY,
) -> float:
    """Simulated seconds from route start until the drone reaches the first survey waypoint."""
    est = estimate(route, start_battery_pct=start_battery_pct, start_pos=start_pos, cfg=energy_cfg)
    total = 0.0
    for leg in est.legs:
        if leg.phase == "survey":
            break
        total += leg.duration_s
    return round(total, 4)


def target_arrival_times_s(
    route: list[dict],
    *,
    start_pos: tuple[float, float, float],
    start_battery_pct: float,
    energy_cfg: EnergyConfig = ENERGY,
) -> list[tuple[tuple[float, float], float]]:
    """Return `((target_lat, target_lon), arrival_s)` for every stop in `route`."""
    est = estimate(route, start_battery_pct=start_battery_pct, start_pos=start_pos, cfg=energy_cfg)
    targets = extract_route_targets(route)
    survey_starts: list[float] = []
    for idx, leg in enumerate(est.legs):
        if leg.phase == "survey" and (idx == 0 or est.legs[idx - 1].phase != "survey"):
            survey_starts.append(round(leg.t0, 4))
    return list(zip(targets, survey_starts, strict=False))


@dataclass(frozen=True)
class Bid:
    task_id: int
    drone_id: str
    arrival_s: float
    free_in_s: float
    start_pos: tuple[float, float, float]
    start_battery_pct: float
    insertion_cost_s: float = 0.0
    insert_into_mission_id: int | None = None
    grouped_task_ids: tuple[int, ...] = ()
    ordered_targets: tuple[tuple[float, float], ...] = ()
    rth_battery_pct: float | None = None


class Allocator(Protocol):
    name: str

    def allocate(
        self,
        db: Session,
        tasks: list[InspectionTask],
        fleet: list[DroneState],
        now: datetime,
        *,
        fleet_cfg: FleetConfig = FLEET,
        energy_cfg: EnergyConfig = ENERGY,
        gate: SafetyGate | None = None,
    ) -> list[Bid]: ...


class BaselineAllocator:
    """Oldest task first, nearest available idle drone that passes the battery reserve check."""

    name = "baseline"

    def allocate(
        self,
        db: Session,
        tasks: list[InspectionTask],
        fleet: list[DroneState],
        now: datetime,
        *,
        fleet_cfg: FleetConfig = FLEET,
        energy_cfg: EnergyConfig = ENERGY,
        gate: SafetyGate | None = None,
    ) -> list[Bid]:
        gate = gate or SafetyGate(db, now, fleet_cfg=fleet_cfg, energy_cfg=energy_cfg)
        energy_cfg = gate.energy_cfg  # wind-adjusted reserve checks
        planner = FlightPlanner(energy=energy_cfg, fleet=fleet_cfg)
        ordered = sorted(tasks, key=_task_order)
        available = [(order, d) for order, d in enumerate(fleet) if d.status == DroneStatus.idle]
        bids: list[Bid] = []

        for task in ordered:
            best: tuple[tuple[float, float, int], int, Bid] | None = None
            for idx, (order, drone) in enumerate(available):
                try:
                    rth = planner.propose(
                        task.lat,
                        task.lon,
                        drone_id=drone.drone_id,
                        start_pos=drone.position,
                        start_battery_pct=drone.battery_pct,
                        return_to_home=True,
                    )
                except OutOfServiceAreaError:
                    best = None
                    break
                if not gate.check(drone, task):
                    continue
                if drone.battery_pct - rth.estimated_battery_pct < energy_cfg.reserve_pct:
                    continue
                dist_m = haversine_m(drone.position[:2], (task.lat, task.lon))
                transit_s = transit_to_target_s(
                    rth.route,
                    start_pos=drone.position,
                    start_battery_pct=drone.battery_pct,
                    energy_cfg=energy_cfg,
                )
                bid = Bid(
                    task_id=task.task_id,
                    drone_id=drone.drone_id,
                    arrival_s=transit_s,
                    free_in_s=0.0,
                    start_pos=drone.position,
                    start_battery_pct=drone.battery_pct,
                )
                score = (dist_m, -drone.battery_pct, order)
                if best is None or score < best[0]:
                    best = (score, idx, bid)

            if best is not None:
                _, used_idx, win_bid = best
                bids.append(win_bid)
                available.pop(used_idx)

        return bids


@dataclass
class _ProjectedDrone:
    drone_id: str
    order: int
    free_in_s: float
    pos: tuple[float, float, float]
    battery_pct: float
    base: tuple[float, float, float]
    at_base_after_s: float
    at_base_bat: float
    rem_to_base_s: float = 0.0
    active_mission_id: int | None = None
    live_pos: tuple[float, float, float] | None = None
    live_bat: float = 0.0
    rem_targets: tuple[tuple[float, float], ...] = ()
    cur_rem_route_s: float = 0.0
    can_mid_leg_insert: bool = False


def _base_recovery(
    free_t: float,
    pos: tuple[float, float, float],
    bat: float,
    base: tuple[float, float, float],
    energy_cfg: EnergyConfig,
) -> tuple[float, float]:
    if _at_base_ground(pos, base):
        if bat < energy_cfg.swap_below_pct:
            return free_t + energy_cfg.swap_duration_s, energy_cfg.full_battery_pct
        return free_t, bat
    ret_est = estimate(_return_route(pos, base), start_battery_pct=bat, start_pos=pos, cfg=energy_cfg)
    landed_t = free_t + ret_est.duration_s
    landed_bat = ret_est.end_battery_pct
    if landed_bat < energy_cfg.swap_below_pct:
        return landed_t + energy_cfg.swap_duration_s, energy_cfg.full_battery_pct
    return landed_t, landed_bat


def _remaining_targets_for_mission(
    route: list[dict],
    elapsed_s: float,
    *,
    start_pos: tuple[float, float, float],
    start_battery_pct: float,
    energy_cfg: EnergyConfig,
) -> tuple[str, list[tuple[float, float]]]:
    est = estimate(route, start_battery_pct=start_battery_pct, start_pos=start_pos, cfg=energy_cfg)
    if elapsed_s >= est.duration_s:
        return "done", []
    cur_leg = next((lg for lg in est.legs if elapsed_s < lg.t1), est.legs[-1])
    targets = extract_route_targets(route)
    survey_end_times: list[float] = []
    for idx, leg in enumerate(est.legs):
        if leg.phase == "survey" and (idx + 1 == len(est.legs) or est.legs[idx + 1].phase != "survey"):
            survey_end_times.append(leg.t1)
    rem = [tgt for tgt, end_t in zip(targets, survey_end_times, strict=False) if end_t > elapsed_s]
    return cur_leg.phase, rem


def _project_drone(
    db: Session,
    d: DroneState,
    order: int,
    now: datetime,
    fleet_cfg: FleetConfig,
    energy_cfg: EnergyConfig,
    *,
    re_tasking: bool = False,
) -> _ProjectedDrone | None:
    if d.status == DroneStatus.offline:
        return None
    base = (d.base_lat, d.base_lon, d.base_alt_m)
    t_now = _utc(now)

    if d.status == DroneStatus.idle:
        base_t, base_bat = _base_recovery(0.0, d.position, d.battery_pct, base, energy_cfg)
        rem_home = (
            0.0
            if _at_base_ground(d.position, base)
            else estimate(
                _return_route(d.position, base),
                start_battery_pct=d.battery_pct,
                start_pos=d.position,
                cfg=energy_cfg,
            ).duration_s
        )
        return _ProjectedDrone(d.drone_id, order, 0.0, d.position, d.battery_pct, base, base_t, base_bat, rem_home)

    if d.status == DroneStatus.swapping:
        return _ProjectedDrone(
            d.drone_id,
            order,
            d.available_sim_s,
            base,
            energy_cfg.full_battery_pct,
            base,
            d.available_sim_s,
            energy_cfg.full_battery_pct,
        )

    if d.status == DroneStatus.returning:
        ret_est = estimate(
            _return_route(d.position, base),
            start_battery_pct=d.battery_pct,
            start_pos=d.position,
            cfg=energy_cfg,
        )
        end_bat = (
            energy_cfg.full_battery_pct
            if ret_est.end_battery_pct < energy_cfg.swap_below_pct
            else ret_est.end_battery_pct
        )
        if re_tasking:
            return _ProjectedDrone(
                d.drone_id,
                order,
                0.0,
                d.position,
                d.battery_pct,
                base,
                d.available_sim_s,
                end_bat,
                rem_to_base_s=ret_est.duration_s,
            )
        return _ProjectedDrone(
            d.drone_id,
            order,
            d.available_sim_s,
            base,
            end_bat,
            base,
            d.available_sim_s,
            end_bat,
        )

    # Flying: project from survey completion (and optional mid-leg splicing when re_tasking=True).
    mission = db.get(Mission, d.active_mission_id) if d.active_mission_id is not None else None
    if mission is None or mission.started_at is None:
        return _ProjectedDrone(
            d.drone_id,
            order,
            d.available_sim_s,
            base,
            energy_cfg.full_battery_pct,
            base,
            d.available_sim_s,
            energy_cfg.full_battery_pct,
        )
    m_start = get_mission_start(db, mission, fleet_cfg=fleet_cfg, energy_cfg=energy_cfg)
    est = estimate(
        mission.flight_plan.route,
        start_battery_pct=m_start.battery_pct,
        start_pos=m_start.pos,
        cfg=energy_cfg,
        extra_survey_dwell_s=m_start.extra_survey_dwell_s,
        max_survey_waypoints_per_stop=m_start.survey_frames,
    )
    m_end = _utc(mission.started_at) + sim_delta(est.duration_s, energy_cfg)
    rem_s = max(0.0, sim_elapsed_s(t_now, m_end, energy_cfg))
    end_pt = est.legs[-1].end
    end_bat = est.end_battery_pct
    base_t, base_bat = _base_recovery(rem_s, end_pt, end_bat, base, energy_cfg)

    if _at_base_ground(end_pt, base) and end_bat < energy_cfg.swap_below_pct:
        return _ProjectedDrone(d.drone_id, order, base_t, base, base_bat, base, base_t, base_bat)

    rem_home_at_end = (
        0.0
        if _at_base_ground(end_pt, base)
        else estimate(
            _return_route(end_pt, base),
            start_battery_pct=end_bat,
            start_pos=end_pt,
            cfg=energy_cfg,
        ).duration_s
    )
    proj = _ProjectedDrone(d.drone_id, order, rem_s, end_pt, end_bat, base, base_t, base_bat, rem_home_at_end)
    if re_tasking:
        elapsed_s = max(0.0, sim_elapsed_s(_utc(mission.started_at), t_now, energy_cfg))
        cur_phase, rem_targets = _remaining_targets_for_mission(
            mission.flight_plan.route,
            elapsed_s,
            start_pos=m_start.pos,
            start_battery_pct=m_start.battery_pct,
            energy_cfg=energy_cfg,
        )
        if cur_phase != "survey" and 0 < len(rem_targets) < fleet_cfg.max_stops_per_plan:
            planner = FlightPlanner(energy=energy_cfg, fleet=fleet_cfg)
            cur_rth = planner.propose_multi(
                rem_targets,
                drone_id=d.drone_id,
                start_pos=d.position,
                start_battery_pct=d.battery_pct,
                return_to_home=True,
            )
            proj.active_mission_id = mission.id
            proj.live_pos = d.position
            proj.live_bat = d.battery_pct
            proj.rem_targets = tuple(rem_targets)
            proj.cur_rem_route_s = cur_rth.estimated_duration_s
            proj.can_mid_leg_insert = True
    return proj


def _bid_from_state(
    task: InspectionTask,
    proj: _ProjectedDrone,
    use_t: float,
    use_pos: tuple[float, float, float],
    use_bat: float,
    planner: FlightPlanner,
    energy_cfg: EnergyConfig,
    *,
    rem_to_base_s: float = 0.0,
    gate: SafetyGate | None = None,
) -> Bid | None:
    try:
        rth = planner.propose(
            task.lat,
            task.lon,
            drone_id=proj.drone_id,
            start_pos=use_pos,
            start_battery_pct=use_bat,
            return_to_home=True,
        )
    except OutOfServiceAreaError:
        return None
    # Only a launch happening now is gated: a projected launch is checked again when it really happens.
    if gate is not None and use_t <= 0.0 and not gate.check(LaunchPoint(proj.drone_id, use_pos, use_bat), task):
        return None
    if use_bat - rth.estimated_battery_pct < energy_cfg.reserve_pct:
        return None
    transit_s = rth.first_transit_s
    extra_s = max(0.0, rth.estimated_duration_s - rem_to_base_s)
    return Bid(
        task_id=task.task_id,
        drone_id=proj.drone_id,
        arrival_s=use_t + transit_s,
        free_in_s=use_t,
        start_pos=use_pos,
        start_battery_pct=use_bat,
        insertion_cost_s=use_t + extra_s,
        ordered_targets=((task.lat, task.lon),),
        rth_battery_pct=rth.estimated_battery_pct,
    )


def _mid_leg_insertion_bid(
    task: InspectionTask,
    proj: _ProjectedDrone,
    planner: FlightPlanner,
    fleet_cfg: FleetConfig,
    energy_cfg: EnergyConfig,
    gate: SafetyGate | None = None,
) -> Bid | None:
    if not proj.can_mid_leg_insert or proj.live_pos is None or proj.active_mission_id is None:
        return None
    if gate is not None:
        flying = LaunchPoint(proj.drone_id, proj.live_pos, proj.live_bat, DroneStatus.flying)
        if not gate.check(flying, task):
            return None
    tgt = (task.lat, task.lon)
    near_route = haversine_m(proj.live_pos[:2], tgt) <= fleet_cfg.multi_stop_radius_m or any(
        haversine_m(stop, tgt) <= fleet_cfg.multi_stop_radius_m for stop in proj.rem_targets
    )
    if not near_route:
        return None

    rem_list = list(proj.rem_targets)
    candidates: list[list[tuple[float, float]]] = [
        rem_list[:pos] + [tgt] + rem_list[pos:] for pos in range(len(rem_list) + 1)
    ]

    best_prop = None
    best_targets: list[tuple[float, float]] | None = None
    for cand in candidates:
        try:
            prop = planner.propose_multi(
                cand,
                drone_id=proj.drone_id,
                start_pos=proj.live_pos,
                start_battery_pct=proj.live_bat,
                return_to_home=True,
            )
        except OutOfServiceAreaError:
            continue
        if proj.live_bat - prop.estimated_battery_pct < energy_cfg.reserve_pct:
            continue
        if best_prop is None or prop.estimated_duration_s < best_prop.estimated_duration_s:
            best_prop = prop
            best_targets = cand

    if best_prop is None or best_targets is None:
        return None

    arrivals = target_arrival_times_s(
        best_prop.route,
        start_pos=proj.live_pos,
        start_battery_pct=proj.live_bat,
        energy_cfg=energy_cfg,
    )
    task_arr = next(
        (t_arr for pos_xy, t_arr in arrivals if haversine_m(pos_xy, tgt) < 1.0),
        best_prop.estimated_duration_s,
    )
    extra_s = max(0.0, best_prop.estimated_duration_s - proj.cur_rem_route_s)
    return Bid(
        task_id=task.task_id,
        drone_id=proj.drone_id,
        arrival_s=task_arr,
        free_in_s=0.0,
        start_pos=proj.live_pos,
        start_battery_pct=proj.live_bat,
        insertion_cost_s=extra_s,
        insert_into_mission_id=proj.active_mission_id,
        ordered_targets=tuple(best_targets),
        rth_battery_pct=best_prop.estimated_battery_pct,
    )


def _candidate_bid(
    task: InspectionTask,
    proj: _ProjectedDrone,
    planner: FlightPlanner,
    fleet_cfg: FleetConfig,
    energy_cfg: EnergyConfig,
    *,
    re_tasking: bool = False,
    gate: SafetyGate | None = None,
) -> Bid | None:
    if re_tasking and proj.can_mid_leg_insert:
        splice_bid = _mid_leg_insertion_bid(task, proj, planner, fleet_cfg, energy_cfg, gate)
        if splice_bid is not None:
            return splice_bid
    direct = _bid_from_state(
        task,
        proj,
        proj.free_in_s,
        proj.pos,
        proj.battery_pct,
        planner,
        energy_cfg,
        rem_to_base_s=proj.rem_to_base_s,
        gate=gate,
    )
    if direct is not None:
        return direct
    if (proj.at_base_after_s, proj.base, proj.at_base_bat) != (proj.free_in_s, proj.pos, proj.battery_pct):
        return _bid_from_state(
            task, proj, proj.at_base_after_s, proj.base, proj.at_base_bat, planner, energy_cfg, gate=gate
        )
    return None


def _attach_nearby_stops(
    primary: InspectionTask,
    win_bid: Bid,
    unassigned: list[InspectionTask],
    planner: FlightPlanner,
    fleet_cfg: FleetConfig,
    energy_cfg: EnergyConfig,
) -> tuple[tuple[int, ...], tuple[tuple[float, float], ...], list[InspectionTask]]:
    grouped_ids = [primary.task_id]
    targets: list[tuple[float, float]] = [(primary.lat, primary.lon)]
    added: list[InspectionTask] = []

    while len(targets) < fleet_cfg.max_stops_per_plan and unassigned:
        last_pt = targets[-1]
        nearby = [
            (haversine_m(last_pt, (t.lat, t.lon)), _utc(t.created_at), t.task_id, t)
            for t in unassigned
            if haversine_m(last_pt, (t.lat, t.lon)) <= fleet_cfg.multi_stop_radius_m
        ]
        if not nearby:
            break
        nearby.sort(key=lambda item: (item[0], item[1], item[2]))
        picked = False
        for _, _, _, cand in nearby:
            cand_targets = [*targets, (cand.lat, cand.lon)]
            try:
                rth = planner.propose_multi(
                    cand_targets,
                    drone_id=win_bid.drone_id,
                    start_pos=win_bid.start_pos,
                    start_battery_pct=win_bid.start_battery_pct,
                    return_to_home=True,
                )
            except OutOfServiceAreaError:
                continue
            if win_bid.start_battery_pct - rth.estimated_battery_pct >= energy_cfg.reserve_pct:
                grouped_ids.append(cand.task_id)
                targets.append((cand.lat, cand.lon))
                added.append(cand)
                unassigned.remove(cand)
                picked = True
                break
        if not picked:
            break

    return tuple(grouped_ids), tuple(targets), added


class AuctionAllocator:
    """Lowest arrival-time (or insertion-cost when re_tasking=True) bidder over all open pairs."""

    name = "auction"
    re_tasking: bool = False

    def __init__(self, *, re_tasking: bool | None = None) -> None:
        if re_tasking is not None:
            self.re_tasking = re_tasking

    def allocate(
        self,
        db: Session,
        tasks: list[InspectionTask],
        fleet: list[DroneState],
        now: datetime,
        *,
        fleet_cfg: FleetConfig = FLEET,
        energy_cfg: EnergyConfig = ENERGY,
        gate: SafetyGate | None = None,
    ) -> list[Bid]:
        gate = gate or SafetyGate(db, now, fleet_cfg=fleet_cfg, energy_cfg=energy_cfg)
        energy_cfg = gate.energy_cfg  # wind-adjusted reserve checks
        active_retask = self.re_tasking or fleet_cfg.re_tasking
        planner = FlightPlanner(energy=energy_cfg, fleet=fleet_cfg)
        projected = [
            p
            for order, d in enumerate(fleet)
            if (p := _project_drone(db, d, order, now, fleet_cfg, energy_cfg, re_tasking=active_retask)) is not None
        ]
        if not projected or not tasks:
            return []
        if not any(p.free_in_s == 0.0 or p.can_mid_leg_insert for p in projected):
            return []

        unassigned = sorted(tasks, key=_task_order)
        immediate_bids: list[Bid] = []
        bid_cache: dict[tuple[int, int], Bid | None] = {
            (t.task_id, p.order): _candidate_bid(
                t, p, planner, fleet_cfg, energy_cfg, re_tasking=active_retask, gate=gate
            )
            for t in unassigned
            for p in projected
        }

        while unassigned:
            if not any(p.free_in_s == 0.0 or p.can_mid_leg_insert for p in projected):
                break
            best_pair: (
                tuple[tuple[int, float, float, datetime, int, int], InspectionTask, _ProjectedDrone, Bid] | None
            ) = None
            for task in unassigned:
                for proj in projected:
                    bid = bid_cache[(task.task_id, proj.order)]
                    if bid is None:
                        continue
                    primary_score = round(bid.insertion_cost_s, 4) if active_retask else round(bid.arrival_s, 4)
                    key = (
                        -task.priority,
                        primary_score,
                        round(bid.arrival_s, 4),
                        _utc(task.created_at),
                        task.task_id,
                        proj.order,
                    )
                    if best_pair is None or key < best_pair[0]:
                        best_pair = (key, task, proj, bid)

            if best_pair is None:
                break

            _, win_task, win_proj, win_bid = best_pair
            unassigned.remove(win_task)

            grouped_ids = (win_task.task_id,)
            targets = win_bid.ordered_targets or ((win_task.lat, win_task.lon),)
            if active_retask and win_bid.insert_into_mission_id is None and win_bid.free_in_s == 0.0:
                grouped_ids, targets, _ = _attach_nearby_stops(
                    win_task, win_bid, unassigned, planner, fleet_cfg, energy_cfg
                )

            final_bid = replace(win_bid, grouped_task_ids=grouped_ids, ordered_targets=targets)
            if final_bid.free_in_s == 0.0:
                immediate_bids.append(final_bid)

            survey_prop = planner.propose_multi(
                list(targets),
                drone_id=win_proj.drone_id,
                start_pos=final_bid.start_pos,
                start_battery_pct=final_bid.start_battery_pct,
                return_to_home=False,
            )
            last_wp = survey_prop.route[-1]
            new_t = final_bid.free_in_s + survey_prop.estimated_duration_s
            new_pos = (float(last_wp["lat"]), float(last_wp["lon"]), float(last_wp["alt"]))
            new_bat = max(0.0, final_bid.start_battery_pct - survey_prop.estimated_battery_pct)
            win_proj.free_in_s = new_t
            win_proj.pos = new_pos
            win_proj.battery_pct = new_bat
            win_proj.can_mid_leg_insert = False
            win_proj.active_mission_id = None
            win_proj.rem_to_base_s = (
                0.0
                if _at_base_ground(new_pos, win_proj.base)
                else estimate(
                    _return_route(new_pos, win_proj.base),
                    start_battery_pct=new_bat,
                    start_pos=new_pos,
                    cfg=energy_cfg,
                ).duration_s
            )
            win_proj.at_base_after_s, win_proj.at_base_bat = _base_recovery(
                new_t, new_pos, new_bat, win_proj.base, energy_cfg
            )
            if not any(p.free_in_s == 0.0 or p.can_mid_leg_insert for p in projected):
                break
            for t in unassigned:
                bid_cache[(t.task_id, win_proj.order)] = _candidate_bid(
                    t, win_proj, planner, fleet_cfg, energy_cfg, re_tasking=active_retask, gate=gate
                )

        return immediate_bids


class InsertionAllocator(AuctionAllocator):
    """Phase 5 scale-up bidder: multi-stop grouping + mid-leg & mid-return insertion."""

    name = "insertion"
    re_tasking = True


class CTADispatchAllocator(InsertionAllocator):
    """Compute-, Thermal-, and Swap-Cliff-Aware Joint Multi-UAV Insertion Allocator.

    Extends `InsertionAllocator` with:
      1. Edge-gateway queue & thermal dwell forecasting (`use_queue_stagger`, `use_thermal_gov`):
         prices projected shared-Pi queueing and thermal throttling at the candidate survey window,
         staggering concurrent arrivals and enforcing RTH battery reserve including hover dwell.
      2. Swap-cliff pricing (`use_swap_pricing`): explicitly penalizes bids that push landing SoC
         across `energy_cfg.swap_below_pct` (triggering `swap_duration_s` downtime), steering tasks
         to drones that either stay cleanly above the threshold or are already committed to swapping.
      3. Full-position route insertion + multi-stop batching aligned with early-exit orbit expectations.
    """

    name = "cta"
    re_tasking = True

    def __init__(
        self,
        *,
        use_thermal_gov: bool = True,
        use_early_exit: bool = True,
        use_swap_pricing: bool = True,
        use_queue_stagger: bool = True,
        use_dwell_forecast: bool = True,
        allow_splice: bool = False,
        allow_batching: bool = False,
        thermal_cfg: ThermalEdgeConfig = THERMAL_EDGE,
    ) -> None:
        super().__init__(re_tasking=True)
        self.use_thermal_gov = use_thermal_gov
        self.use_early_exit = use_early_exit
        self.use_swap_pricing = use_swap_pricing
        self.use_queue_stagger = use_queue_stagger
        self.use_dwell_forecast = use_dwell_forecast
        self.allow_splice = allow_splice
        self.allow_batching = allow_batching
        self.thermal_cfg = thermal_cfg

    def _swap_cliff_penalty_s(
        self,
        bid: Bid,
        proj: _ProjectedDrone,
        planner: FlightPlanner,
        energy_cfg: EnergyConfig,
        extra_dwell_s: float = 0.0,
        landed_without_cache: dict[str, float] | None = None,
    ) -> float:
        if not self.use_swap_pricing:
            return 0.0
        if bid.rth_battery_pct is not None:
            rth_bat = bid.rth_battery_pct
        else:
            targets = list(bid.ordered_targets) or []
            if not targets:
                return 0.0
            try:
                rth = planner.propose_multi(
                    targets,
                    drone_id=bid.drone_id,
                    start_pos=bid.start_pos,
                    start_battery_pct=bid.start_battery_pct,
                    return_to_home=True,
                )
            except OutOfServiceAreaError:
                return 0.0
            rth_bat = rth.estimated_battery_pct
        hover_bat = extra_dwell_s * phase_drain_pct_per_s("hover", energy_cfg)
        landed_with = bid.start_battery_pct - rth_bat - hover_bat
        if landed_with < energy_cfg.reserve_pct:
            return float("inf")

        # Determine whether the drone would already require a swap without this new task.
        if landed_without_cache is not None and proj.drone_id in landed_without_cache:
            landed_without = landed_without_cache[proj.drone_id]
        elif _at_base_ground(proj.pos, proj.base):
            landed_without = proj.battery_pct
        else:
            ret_est = estimate(
                _return_route(proj.pos, proj.base),
                start_battery_pct=proj.battery_pct,
                start_pos=proj.pos,
                cfg=energy_cfg,
            )
            landed_without = ret_est.end_battery_pct
        if landed_without_cache is not None:
            landed_without_cache[proj.drone_id] = landed_without

        crosses_cliff = landed_without >= energy_cfg.swap_below_pct and landed_with < energy_cfg.swap_below_pct
        if crosses_cliff:
            return self.thermal_cfg.swap_cliff_weight * energy_cfg.swap_duration_s
        return 0.0

    def allocate_with_gateway(
        self,
        db: Session,
        tasks: list[InspectionTask],
        fleet: list[DroneState],
        now: datetime,
        *,
        gateway: GatewayQueueSimulator | None = None,
        sim_origin: datetime | None = None,
        fleet_cfg: FleetConfig = FLEET,
        energy_cfg: EnergyConfig = ENERGY,
        gate: SafetyGate | None = None,
    ) -> list[Bid]:
        gate = gate or SafetyGate(db, now, fleet_cfg=fleet_cfg, energy_cfg=energy_cfg)
        energy_cfg = gate.energy_cfg  # wind-adjusted reserve checks
        planner = FlightPlanner(energy=energy_cfg, fleet=fleet_cfg)
        projected = [
            p
            for order, d in enumerate(fleet)
            if (p := _project_drone(db, d, order, now, fleet_cfg, energy_cfg, re_tasking=True)) is not None
        ]
        if not projected or not tasks:
            return []
        if not self.allow_splice:
            for p in projected:
                p.can_mid_leg_insert = False
        if not any(p.free_in_s == 0.0 or p.can_mid_leg_insert for p in projected):
            return []

        now_s = max(0.0, sim_elapsed_s(_utc(sim_origin), _utc(now), energy_cfg)) if sim_origin is not None else 0.0
        unassigned = sorted(tasks, key=_task_order)
        immediate_bids: list[Bid] = []
        virtual_windows: list[tuple[float, float]] = []
        landed_without_cache: dict[str, float] = {}
        bid_cache: dict[tuple[int, int], Bid | None] = {
            (t.task_id, p.order): _candidate_bid(
                t, p, planner, fleet_cfg, energy_cfg, re_tasking=self.allow_splice, gate=gate
            )
            for t in unassigned
            for p in projected
        }

        while unassigned:
            if not any(p.free_in_s == 0.0 or p.can_mid_leg_insert for p in projected):
                break
            best_pair: (
                tuple[tuple[float, float, datetime, int, int], InspectionTask, _ProjectedDrone, Bid] | None
            ) = None
            for task in unassigned:
                for proj in projected:
                    bid = bid_cache[(task.task_id, proj.order)]
                    if bid is None:
                        continue

                    extra_dwell_s = 0.0
                    queue_penalty_s = 0.0
                    thermal_penalty_s = 0.0
                    if gateway is not None and self.use_dwell_forecast:
                        cand_arr_s = now_s + bid.arrival_s
                        forecast = gateway.forecast_survey(cand_arr_s)
                        extra_dwell_s = forecast.total_dwell_s
                        # Account for virtual overlap with other immediate bids selected in this same tick.
                        virt_overlap = sum(
                            max(0.0, min(b, cand_arr_s + max(8.0, forecast.total_dwell_s)) - max(a, cand_arr_s))
                            for a, b in virtual_windows
                        )
                        if self.use_queue_stagger:
                            queue_penalty_s = self.thermal_cfg.queue_stagger_weight * (
                                forecast.queue_wait_s
                                + forecast.service_s
                                + self.thermal_cfg.virtual_overlap_weight * virt_overlap
                            )
                        if self.use_thermal_gov and forecast.end_temp_c > self.thermal_cfg.t_warn_c:
                            thermal_penalty_s = self.thermal_cfg.thermal_penalty_s_per_c * (
                                forecast.end_temp_c - self.thermal_cfg.t_warn_c
                            )

                    swap_pen_s = self._swap_cliff_penalty_s(
                        bid, proj, planner, energy_cfg, extra_dwell_s, landed_without_cache
                    )
                    if swap_pen_s == float("inf"):
                        continue

                    # Arrival-first cross-layer score: prevents naive insertion from starving idle drones
                    # while balancing marginal route length, shared-gateway queue/thermal dwell, and swap cliffs.
                    cta_score = round(
                        bid.arrival_s
                        + self.thermal_cfg.insertion_cost_weight * bid.insertion_cost_s
                        + queue_penalty_s
                        + thermal_penalty_s
                        + swap_pen_s,
                        4,
                    )
                    key = (cta_score, round(bid.arrival_s, 4), _utc(task.created_at), task.task_id, proj.order)
                    if best_pair is None or key < best_pair[0]:
                        best_pair = (key, task, proj, bid)

            if best_pair is None:
                break

            _, win_task, win_proj, win_bid = best_pair
            unassigned.remove(win_task)

            grouped_ids = (win_task.task_id,)
            targets = win_bid.ordered_targets or ((win_task.lat, win_task.lon),)
            # Only batch extra nearby stops when enabled and no other drone is currently idle.
            other_idle = any(p is not win_proj and p.free_in_s == 0.0 for p in projected)
            if (
                self.allow_batching
                and not other_idle
                and win_bid.insert_into_mission_id is None
                and win_bid.free_in_s == 0.0
            ):
                grouped_ids, targets, _ = _attach_nearby_stops(
                    win_task, win_bid, unassigned, planner, fleet_cfg, energy_cfg
                )

            final_bid = replace(win_bid, grouped_task_ids=grouped_ids, ordered_targets=targets)
            if final_bid.free_in_s == 0.0:
                immediate_bids.append(final_bid)

            survey_prop = planner.propose_multi(
                list(targets),
                drone_id=win_proj.drone_id,
                start_pos=final_bid.start_pos,
                start_battery_pct=final_bid.start_battery_pct,
                return_to_home=False,
            )
            dwell_est_s = 0.0
            if gateway is not None and self.use_dwell_forecast:
                fc = gateway.forecast_survey(now_s + final_bid.arrival_s)
                dwell_est_s = fc.total_dwell_s * len(targets)
                win_start = now_s + final_bid.arrival_s
                virtual_windows.append((win_start, win_start + max(10.0, dwell_est_s)))

            last_wp = survey_prop.route[-1]
            new_t = final_bid.free_in_s + survey_prop.estimated_duration_s + dwell_est_s
            new_pos = (float(last_wp["lat"]), float(last_wp["lon"]), float(last_wp["alt"]))
            dwell_bat = dwell_est_s * phase_drain_pct_per_s("hover", energy_cfg)
            new_bat = max(0.0, final_bid.start_battery_pct - survey_prop.estimated_battery_pct - dwell_bat)
            win_proj.free_in_s = new_t
            win_proj.pos = new_pos
            win_proj.battery_pct = new_bat
            win_proj.can_mid_leg_insert = False
            win_proj.active_mission_id = None
            win_proj.rem_to_base_s = (
                0.0
                if _at_base_ground(new_pos, win_proj.base)
                else estimate(
                    _return_route(new_pos, win_proj.base),
                    start_battery_pct=new_bat,
                    start_pos=new_pos,
                    cfg=energy_cfg,
                ).duration_s
            )
            win_proj.at_base_after_s, win_proj.at_base_bat = _base_recovery(
                new_t, new_pos, new_bat, win_proj.base, energy_cfg
            )
            landed_without_cache.pop(win_proj.drone_id, None)
            if not any(p.free_in_s == 0.0 or p.can_mid_leg_insert for p in projected):
                break
            for t in unassigned:
                bid_cache[(t.task_id, win_proj.order)] = _candidate_bid(
                    t, win_proj, planner, fleet_cfg, energy_cfg, re_tasking=self.allow_splice, gate=gate
                )

        return immediate_bids

    def allocate(
        self,
        db: Session,
        tasks: list[InspectionTask],
        fleet: list[DroneState],
        now: datetime,
        *,
        fleet_cfg: FleetConfig = FLEET,
        energy_cfg: EnergyConfig = ENERGY,
        gate: SafetyGate | None = None,
    ) -> list[Bid]:
        return self.allocate_with_gateway(
            db,
            tasks,
            fleet,
            now,
            gateway=None,
            sim_origin=None,
            fleet_cfg=fleet_cfg,
            energy_cfg=energy_cfg,
            gate=gate,
        )


_ALLOCATORS: dict[str, type[BaselineAllocator] | type[AuctionAllocator]] = {
    "baseline": BaselineAllocator,
    "auction": AuctionAllocator,
    "insertion": InsertionAllocator,
    "cta": CTADispatchAllocator,
}


def get_allocator(name: str) -> Allocator:
    cls = _ALLOCATORS.get(name)
    if cls is None:
        raise ValueError(f"unknown allocator {name!r}, expected one of {list(_ALLOCATORS)}")
    return cls()


# ---------------------------------------------------------------------------
# Seeded scenario runner and comparison tables
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ScenarioResult:
    scenario: str
    allocator: str
    seed: int
    drones: int
    reports_total: int
    tasks_total: int
    tasks_served: int
    tasks_left: int
    mean_wait_s: float
    worst_wait_s: float
    battery_used_pct: float


def _generate_arrivals(
    *,
    seed: int,
    n_reports: int,
    span_s: float,
    interval_s: float | None,
    fleet_cfg: FleetConfig,
    sc_cfg: ScenarioConfig,
) -> list[tuple[float, float, float]]:
    rng = random.Random(seed)
    base = (fleet_cfg.base_lat, fleet_cfg.base_lon)
    if interval_s is None:
        offsets = sorted(rng.uniform(0.0, span_s) for _ in range(n_reports))
    else:
        offsets = [i * interval_s for i in range(n_reports)]

    arrivals: list[tuple[float, float, float]] = []
    for offset in offsets:
        dist = rng.uniform(sc_cfg.min_target_dist_m, sc_cfg.max_target_dist_m)
        brg = rng.uniform(0.0, 360.0)
        lat, lon = destination(base, brg, dist)
        arrivals.append((offset, round(lat, 6), round(lon, 6)))
    return arrivals


def _total_battery_used(db: Session, fleet_cfg: FleetConfig, energy_cfg: EnergyConfig) -> float:
    from app.models import FlightPlan
    from app.services.dispatcher import get_pre_splice_battery_used

    base = (fleet_cfg.base_lat, fleet_cfg.base_lon, fleet_cfg.base_alt_m)
    total = 0.0
    for drone_id in fleet_cfg.drone_ids:
        missions = list(
            db.scalars(
                select(Mission)
                .join(FlightPlan, Mission.flight_plan_id == FlightPlan.id)
                .where(FlightPlan.drone_id == drone_id, Mission.started_at.is_not(None))
                .order_by(Mission.started_at.asc(), Mission.id.asc())
            ).all()
        )
        for idx, m in enumerate(missions):
            assert m.started_at is not None
            m_start = get_mission_start(db, m, fleet_cfg=fleet_cfg, energy_cfg=energy_cfg)
            est = estimate(
                m.flight_plan.route,
                start_battery_pct=m_start.battery_pct,
                start_pos=m_start.pos,
                cfg=energy_cfg,
                extra_survey_dwell_s=m_start.extra_survey_dwell_s,
                max_survey_waypoints_per_stop=m_start.survey_frames,
            )
            stored_end = get_mission_end(db, m)
            if stored_end is not None:
                m_end = (
                    _utc(m.finished_at)
                    if m.finished_at is not None
                    else _utc(m.started_at) + sim_delta(est.duration_s, energy_cfg)
                )
                end_pt = stored_end.pos
                end_bat = stored_end.battery_pct
                total += max(0.0, m_start.battery_pct - end_bat) + get_pre_splice_battery_used(db, m.id)
            else:
                m_end = _utc(m.started_at) + sim_delta(est.duration_s, energy_cfg)
                end_pt = est.legs[-1].end
                end_bat = est.end_battery_pct
                total += est.battery_used_pct + get_pre_splice_battery_used(db, m.id)

            if not _at_base_ground(end_pt, base):
                ret_route = _return_route(end_pt, base)
                ret_est = estimate(ret_route, start_battery_pct=end_bat, start_pos=end_pt, cfg=energy_cfg)
                ret_done_at = m_end + sim_delta(ret_est.duration_s, energy_cfg)
                next_start = (
                    _utc(missions[idx + 1].started_at)
                    if (idx + 1 < len(missions) and missions[idx + 1].started_at is not None)
                    else None
                )
                if next_start is not None and next_start < ret_done_at:
                    after_s = max(0.0, sim_elapsed_s(m_end, next_start, energy_cfg))
                    if after_s > 1e-6:
                        sample = telemetry_at(
                            ret_route,
                            after_s,
                            drone_id,
                            base,
                            start_battery_pct=end_bat,
                            start_pos=end_pt,
                            energy_cfg=energy_cfg,
                        )
                        total += max(0.0, end_bat - float(sample["battery_pct"]))
                else:
                    total += ret_est.battery_used_pct
    return round(total, 2)


def count_battery_swaps(db: Session, fleet_cfg: FleetConfig, energy_cfg: EnergyConfig) -> int:
    """Count how many base battery swaps (`landed_battery < swap_below_pct`) were triggered in a run."""
    from app.models import FlightPlan

    base = (fleet_cfg.base_lat, fleet_cfg.base_lon, fleet_cfg.base_alt_m)
    swaps = 0
    for drone_id in fleet_cfg.drone_ids:
        missions = list(
            db.scalars(
                select(Mission)
                .join(FlightPlan, Mission.flight_plan_id == FlightPlan.id)
                .where(FlightPlan.drone_id == drone_id, Mission.started_at.is_not(None))
                .order_by(Mission.started_at.asc(), Mission.id.asc())
            ).all()
        )
        for idx, m in enumerate(missions):
            assert m.started_at is not None
            m_start = get_mission_start(db, m, fleet_cfg=fleet_cfg, energy_cfg=energy_cfg)
            est = estimate(
                m.flight_plan.route,
                start_battery_pct=m_start.battery_pct,
                start_pos=m_start.pos,
                cfg=energy_cfg,
                extra_survey_dwell_s=m_start.extra_survey_dwell_s,
                max_survey_waypoints_per_stop=m_start.survey_frames,
            )
            stored_end = get_mission_end(db, m)
            if stored_end is not None:
                m_end = (
                    _utc(m.finished_at)
                    if m.finished_at is not None
                    else _utc(m.started_at) + sim_delta(est.duration_s, energy_cfg)
                )
                end_pt = stored_end.pos
                end_bat = stored_end.battery_pct
            else:
                m_end = _utc(m.started_at) + sim_delta(est.duration_s, energy_cfg)
                end_pt = est.legs[-1].end
                end_bat = est.end_battery_pct

            if _at_base_ground(end_pt, base):
                if end_bat < energy_cfg.swap_below_pct:
                    swaps += 1
                continue
            ret_est = estimate(_return_route(end_pt, base), start_battery_pct=end_bat, start_pos=end_pt, cfg=energy_cfg)
            ret_done_at = m_end + sim_delta(ret_est.duration_s, energy_cfg)
            next_start = (
                _utc(missions[idx + 1].started_at)
                if (idx + 1 < len(missions) and missions[idx + 1].started_at is not None)
                else None
            )
            if next_start is not None and next_start < ret_done_at:
                continue
            if ret_est.end_battery_pct < energy_cfg.swap_below_pct:
                swaps += 1
    return swaps


def run_scenario(
    *,
    scenario: str,
    allocator: str,
    seed: int,
    n_reports: int,
    span_s: float = 60.0,
    interval_s: float | None = None,
    n_drones: int = 3,
    fleet_cfg: FleetConfig = FLEET,
    energy_cfg: EnergyConfig = ENERGY,
    sc_cfg: ScenarioConfig = SCENARIOS,
) -> ScenarioResult:
    """Run one seeded report arrival trace in memory with fast simulated clock."""
    from app.services.dispatcher import TaskStatus, dispatch_tick, enqueue_report, list_tasks
    from app.services.safety import set_weather_override

    energy_cfg = replace(energy_cfg, time_scale=1.0)  # the scenario clock is already simulated seconds
    drone_ids = tuple(f"sim-uav-{i + 1}" for i in range(n_drones))
    active_fleet = replace(fleet_cfg, drone_ids=drone_ids, allocator=allocator)
    arrivals = _generate_arrivals(
        seed=seed,
        n_reports=n_reports,
        span_s=span_s,
        interval_s=interval_s,
        fleet_cfg=active_fleet,
        sc_cfg=sc_cfg,
    )

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    local = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    t0 = datetime(2026, 11, 16, 10, 0, tzinfo=UTC)

    with local() as db:
        db.info["offline_sim"] = True  # never send frames to a configured Pi from an offline scenario
        set_weather_override(db, 0.0)  # scenarios compare allocators, not weather
        arrival_idx = 0
        cursor_s = 0.0
        while cursor_s <= sc_cfg.horizon_s:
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
                    allocator=allocator,
                    fleet_cfg=active_fleet,
                    energy_cfg=energy_cfg,
                )
                arrival_idx += 1

            t_cur = t0 + timedelta(seconds=cursor_s)
            dispatch_tick(db, now=t_cur, allocator=allocator, fleet_cfg=active_fleet, energy_cfg=energy_cfg)

            if arrival_idx >= len(arrivals):
                tasks = list_tasks(db)
                flying = list(db.scalars(select(Mission).where(Mission.state.in_(FLYING_STATES))).all())
                if not flying and all(t.status != TaskStatus.queued for t in tasks):
                    break
            cursor_s += sc_cfg.step_s

        tasks = list_tasks(db)
        served = [t for t in tasks if t.status == TaskStatus.completed and t.mission_id is not None]
        left = [t for t in tasks if t.status in (TaskStatus.queued, TaskStatus.dispatched, TaskStatus.flagged)]
        waits: list[float] = []
        for task in served:
            m = db.get(Mission, task.mission_id)
            if m is None or m.started_at is None:
                continue
            m_start = get_mission_start(db, m, fleet_cfg=active_fleet, energy_cfg=energy_cfg)
            arrivals_for_m = target_arrival_times_s(
                m.flight_plan.route,
                start_pos=m_start.pos,
                start_battery_pct=m_start.battery_pct,
                energy_cfg=energy_cfg,
            )
            if arrivals_for_m:
                _, transit_s = min(
                    arrivals_for_m,
                    key=lambda item: haversine_m(item[0], (task.lat, task.lon)),
                )
            else:
                transit_s = transit_to_target_s(
                    m.flight_plan.route,
                    start_pos=m_start.pos,
                    start_battery_pct=m_start.battery_pct,
                    energy_cfg=energy_cfg,
                )
            arrival_t = _utc(m.started_at) + timedelta(seconds=transit_s)
            waits.append(max(0.0, (arrival_t - _utc(task.created_at)).total_seconds()))

        mean_wait = round(sum(waits) / len(waits), 2) if waits else 0.0
        worst_wait = round(max(waits), 2) if waits else 0.0
        bat_used = _total_battery_used(db, active_fleet, energy_cfg)

    return ScenarioResult(
        scenario=scenario,
        allocator=allocator,
        seed=seed,
        drones=n_drones,
        reports_total=n_reports,
        tasks_total=len(tasks),
        tasks_served=len(served),
        tasks_left=len(left),
        mean_wait_s=mean_wait,
        worst_wait_s=worst_wait,
        battery_used_pct=bat_used,
    )


def compare_allocators(
    *,
    scenario: str = "burst",
    seeds: tuple[int, ...] = SCENARIOS.seeds,
    n_reports: int = SCENARIOS.burst_reports,
    span_s: float = SCENARIOS.burst_span_s,
    interval_s: float | None = None,
    n_drones: int = 3,
    allocators: tuple[str, ...] = ("baseline", "auction"),
) -> list[ScenarioResult]:
    """Compare allocators side-by-side on identical seeded report traces."""
    results: list[ScenarioResult] = []
    for seed in seeds:
        for alloc_name in allocators:
            results.append(
                run_scenario(
                    scenario=scenario,
                    allocator=alloc_name,
                    seed=seed,
                    n_reports=n_reports,
                    span_s=span_s,
                    interval_s=interval_s,
                    n_drones=n_drones,
                )
            )
    return results


def run_scale_out(
    *,
    seeds: tuple[int, ...] = SCENARIOS.seeds,
    drone_counts: tuple[int, ...] = SCENARIOS.scale_out_drones,
    n_reports: int = SCENARIOS.scale_out_reports,
    span_s: float = SCENARIOS.scale_out_span_s,
    allocator: str = "auction",
) -> list[ScenarioResult]:
    """Measure how wait time changes with 3, 5, and 10 drones on the same burst seeds."""
    results: list[ScenarioResult] = []
    for seed in seeds:
        for count in drone_counts:
            results.append(
                run_scenario(
                    scenario="scale-out",
                    allocator=allocator,
                    seed=seed,
                    n_reports=n_reports,
                    span_s=span_s,
                    n_drones=count,
                )
            )
    return results


def format_comparison_table(results: list[ScenarioResult]) -> str:
    """Format scenario metrics as a markdown table."""
    header = (
        "| Scenario | Allocator | Seed | Drones | Tasks (served/total) | Left "
        "| Mean wait (s) | Worst wait (s) | Battery used (%) |\n"
        "|---|---|---:|---:|---:|---:|---:|---:|---:|"
    )
    rows = [
        f"| {r.scenario} | {r.allocator} | {r.seed} | {r.drones} "
        f"| {r.tasks_served}/{r.tasks_total} | {r.tasks_left} "
        f"| {r.mean_wait_s:.1f} | {r.worst_wait_s:.1f} | {r.battery_used_pct:.1f} |"
        for r in results
    ]
    return "\n".join([header, *rows])
