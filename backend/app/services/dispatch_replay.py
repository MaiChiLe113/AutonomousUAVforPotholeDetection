"""Build a deterministic, playable comparison from two paper simulator runs."""

from __future__ import annotations

from dataclasses import replace
from itertools import pairwise
from math import isclose
from statistics import fmean
from typing import Any

from app.services.fleet import _return_route
from app.services.paper_eval import PAPER_POLICIES, PaperPolicySpec, run_paper_episode
from config import ENERGY, FLEET, EnergyConfig
from sim.energy import RouteEstimate, destination, estimate
from sim.mock_flight import telemetry_at

_SCENARIO = "district-1-dispatch"
_SEED = 100
_FEATURED_REPORT = 4
_DRONE_IDS = ("sim-uav-1", "sim-uav-2", "sim-uav-3")
_POLICIES = (
    ("SSI-Auction+EE+GW", "Base-waiting auction"),
    ("CTA-Dispatch", "Single-stop diversion"),
)
# (Elapsed seconds, bearing from the base, distance from the base in metres).
# The eastbound first flight finishes its survey before the fourth report arrives.
_REPORT_SITES = (
    (0.0, 90, 500),
    (0.0, 315, 1580),
    (0.0, 205, 1640),
    (113.0, 68, 465),
    (215.0, 18, 1760),
    (220.0, 257, 1840),
    (224.0, 120, 1750),
    (228.0, 340, 1605),
    (232.0, 60, 1765),
    (236.0, 180, 1810),
)


def _pose(position: tuple[float, float, float], battery_pct: float) -> dict[str, float]:
    lat, lon, altitude_m = position
    return {
        "lat": round(lat, 7),
        "lon": round(lon, 7),
        "altitude_m": round(altitude_m, 3),
        "battery_pct": round(battery_pct, 2),
    }


def _start_position(route: dict[str, Any]) -> tuple[float, float, float]:
    start = route["start"]
    return start["lat"], start["lon"], start["alt_m"]


def _same_pose(first: dict[str, float], second: dict[str, float]) -> bool:
    return all(
        isclose(first[key], second[key], rel_tol=0, abs_tol=tolerance)
        for key, tolerance in (("lat", 1e-6), ("lon", 1e-6), ("altitude_m", 0.02), ("battery_pct", 0.02))
    )


def _flight_segments(
    flight: RouteEstimate,
    start_s: float,
    end_s: float,
    end_pose: dict[str, float],
    mission_id: int,
    *,
    returning: bool = False,
) -> list[dict[str, Any]]:
    segments = []
    for index, leg in enumerate(flight.legs):
        leg_start = round(start_s + leg.t0, 4)
        leg_end = end_s if index == len(flight.legs) - 1 else min(round(start_s + leg.t1, 4), end_s)
        if leg_end > leg_start:
            segments.append(
                {
                    "mission_id": mission_id,
                    "phase": "return" if returning else leg.phase,
                    "start_s": leg_start,
                    "end_s": leg_end,
                    "start": _pose(leg.start, leg.b0),
                    "end": end_pose if leg_end == end_s else _pose(leg.end, leg.b1),
                    "heading_deg": round(leg.heading, 2),
                }
            )
        if leg_end >= end_s:
            break
    return segments


def _drone_trace(
    routes: list[dict[str, Any]],
    base: tuple[float, float, float],
    energy: EnergyConfig,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    track = []
    missions = []
    events = []
    launch_mode = "base"
    for i, route in enumerate(routes):
        mission_id = route["mission_id"]
        (report_id,) = route["report_ids"]
        drone_id = route["drone_id"]
        start = route["start"]
        dispatch_s = round(route["dispatch_s"], 4)
        finish_s = round(route["finished_s"], 4)
        flight = estimate(
            route["route"],
            start_battery_pct=start["battery_pct"],
            start_pos=_start_position(route),
            cfg=energy,
            extra_survey_dwell_s=start["extra_survey_dwell_s"],
            max_survey_waypoints_per_stop=start["survey_frames"],
        )
        if not isclose(dispatch_s + flight.duration_s, finish_s, rel_tol=0, abs_tol=1e-4):
            raise ValueError(f"Mission {mission_id} timing differs from the simulator")

        survey_s = round(dispatch_s + next(leg.t0 for leg in flight.legs if leg.phase == "survey"), 4)
        survey_end = flight.legs[-1].end
        survey_end_pose = _pose(survey_end, flight.end_battery_pct)
        track.extend(_flight_segments(flight, dispatch_s, finish_s, survey_end_pose, mission_id))
        launch_event = {"base": "dispatched", "chained": "chained", "diversion": "diverted"}[launch_mode]
        mission_events = [(launch_event, dispatch_s), ("survey_started", survey_s), ("survey_completed", finish_s)]

        return_route = _return_route(survey_end, base)
        return_flight = estimate(
            return_route, start_battery_pct=flight.end_battery_pct, start_pos=survey_end, cfg=energy
        )
        home_s = round(finish_s + return_flight.duration_s, 4)
        next_route = routes[i + 1] if i + 1 < len(routes) else None
        next_s = round(next_route["dispatch_s"], 4) if next_route else float("inf")
        return_end_s = min(home_s, next_s)
        return_pose = _pose(base, return_flight.end_battery_pct)
        returned_s = home_s
        next_launch_mode = "base"
        if next_route and next_s < home_s:
            if next_s < finish_s:
                raise ValueError(f"Overlapping missions for {drone_id}")
            returned_s = None
            next_launch_mode = "diversion" if next_s > finish_s else "chained"
            next_start = next_route["start"]
            return_pose = _pose(_start_position(next_route), next_start["battery_pct"])
            sample = telemetry_at(
                return_route,
                return_end_s - finish_s,
                drone_id,
                base,
                start_battery_pct=flight.end_battery_pct,
                start_pos=survey_end,
                energy_cfg=energy,
            )
            sample_pose = _pose((sample["lat"], sample["lon"], sample["altitude_m"]), sample["battery_pct"])
            if not _same_pose(return_pose, sample_pose):
                raise ValueError(f"{drone_id} changes position or battery at the start of a diversion")

        if return_end_s > finish_s:
            track.extend(
                _flight_segments(return_flight, finish_s, return_end_s, return_pose, mission_id, returning=True)
            )
            mission_events.append(("return_started", finish_s))
        if returned_s is not None:
            mission_events.append(("landed", returned_s))
            if return_flight.end_battery_pct < energy.swap_below_pct:
                swap_end = round(returned_s + energy.swap_duration_s, 4)
                track.append(
                    {
                        "mission_id": mission_id,
                        "phase": "swap",
                        "start_s": returned_s,
                        "end_s": swap_end,
                        "start": return_pose,
                        "end": _pose(base, energy.full_battery_pct),
                        "heading_deg": 0.0,
                    }
                )
                mission_events.extend((("swap_started", returned_s), ("swap_completed", swap_end)))

        missions.append(
            {
                "mission_id": mission_id,
                "drone_id": drone_id,
                "report_id": report_id,
                "launch_mode": launch_mode,
                "dispatch_s": dispatch_s,
                "survey_start_s": survey_s,
                "survey_complete_s": finish_s,
                "landed_s": returned_s,
                "projected_landing_battery_pct": return_flight.end_battery_pct,
            }
        )
        events.extend(
            {"t_s": t, "type": kind, "mission_id": mission_id, "drone_id": drone_id, "report_id": report_id}
            for kind, t in mission_events
        )
        launch_mode = next_launch_mode
    return track, missions, events


def _run_replay(
    policy: PaperPolicySpec,
    label: str,
    reports: list[dict[str, Any]],
    base: tuple[float, float, float],
    energy: EnergyConfig,
) -> dict[str, Any]:
    arrivals = [(report["arrival_s"], report["lat"], report["lon"]) for report in reports]
    episode, details = run_paper_episode(
        policy,
        workload=_SCENARIO,
        seed=_SEED,
        n_drones=len(_DRONE_IDS),
        fleet_cfg=replace(FLEET, re_tasking=False),
        energy_cfg=energy,
        return_details=True,
        report_arrivals=arrivals,
    )
    if details["arrivals"] != arrivals or episode.tasks_served != len(arrivals):
        raise ValueError(f"{label} did not complete the common report schedule")
    routes = details["mission_routes"]
    if any(
        len(route["report_ids"]) != 1 or route["dispatch_s"] is None or route["finished_s"] is None for route in routes
    ):
        raise ValueError(f"{label} contains a multi-stop or unfinished mission")
    routes = sorted(routes, key=lambda route: (route["dispatch_s"], route["mission_id"]))

    tracks = {}
    missions = []
    events = [
        {"t_s": report["arrival_s"], "type": "report_queued", "report_id": report["report_id"]} for report in reports
    ]
    for drone_id in _DRONE_IDS:
        drone_routes = [route for route in routes if route["drone_id"] == drone_id]
        track, drone_missions, drone_events = _drone_trace(drone_routes, base, energy)
        tracks[drone_id] = track
        missions.extend(drone_missions)
        events.extend(drone_events)

    arrivals_by_id = {report["report_id"]: report["arrival_s"] for report in reports}
    if sorted(mission["report_id"] for mission in missions) != sorted(arrivals_by_id):
        raise ValueError(f"{label} must complete one mission per report")
    waits = {
        mission["report_id"]: mission["survey_start_s"] - arrivals_by_id[mission["report_id"]] for mission in missions
    }
    swaps = sum(event["type"] == "swap_started" for event in events)
    if swaps != episode.battery_swaps:
        raise ValueError(f"{label} replay does not reproduce the simulator's battery swap count")
    return {
        "policy_id": policy.policy_id,
        "label": label,
        "metrics": {
            "reports_served": episode.tasks_served,
            "featured_report_wait_s": round(waits[_FEATURED_REPORT], 4),
            "mean_survey_wait_s": round(fmean(waits.values()), 4),
            "battery_swaps": swaps,
        },
        "missions": sorted(missions, key=lambda mission: mission["mission_id"]),
        "events": sorted(events, key=lambda event: event["t_s"]),
        "tracks": tracks,
    }


def _check_comparison(runs: list[dict[str, Any]], release_s: float, energy: EnergyConfig) -> None:
    featured = []
    for run in runs:
        mission = next(mission for mission in run["missions"] if mission["report_id"] == _FEATURED_REPORT)
        featured.append(mission)
        drone_id = mission["drone_id"]
        returning = any(
            segment["phase"] == "return" and segment["start_s"] < release_s <= segment["end_s"]
            for segment in run["tracks"][drone_id]
        )
        busy = {
            other["drone_id"]
            for other in run["missions"]
            if other["drone_id"] != drone_id and other["dispatch_s"] <= release_s < other["survey_complete_s"]
        }
        if not returning or len(busy) != len(_DRONE_IDS) - 1:
            raise ValueError("The featured report must arrive with one UAV returning and two in active missions")
        if any(
            other["landed_s"] is not None and other["projected_landing_battery_pct"] < energy.reserve_pct
            for other in run["missions"]
        ):
            raise ValueError("A UAV returned without the required battery reserve")
        for drone_track in run["tracks"].values():
            for before, after in pairwise(drone_track):
                if before["end_s"] > after["start_s"]:
                    raise ValueError("UAV playback segments overlap")
                if not _same_pose(before["end"], after["start"]):
                    raise ValueError("UAV playback segments must join at the same position and battery")

    auction, diversion = featured
    if auction["drone_id"] != diversion["drone_id"]:
        raise ValueError("The same UAV must serve the featured report in both runs")
    if auction["launch_mode"] != "base" or diversion["launch_mode"] != "diversion":
        raise ValueError("The auction must wait for a base launch and the single-stop policy must divert in flight")
    if diversion["dispatch_s"] != release_s or diversion["survey_start_s"] >= auction["survey_start_s"]:
        raise ValueError("The diversion must launch on report arrival and start surveying sooner")
    if diversion["landed_s"] is None:
        raise ValueError("The featured UAV must return to base after the diversion with its reserve")


def build_dispatch_replay() -> dict[str, Any]:
    """Generate and verify the common-input dispatch comparison for the web demo."""
    energy = replace(ENERGY, power_model="multirotor", time_scale=1.0)
    base = FLEET.base_lat, FLEET.base_lon, FLEET.base_alt_m
    reports = []
    for report_id, (arrival_s, bearing, distance) in enumerate(_REPORT_SITES, start=1):
        lat, lon = destination(base[:2], bearing, distance)
        reports.append({"report_id": report_id, "arrival_s": arrival_s, "lat": round(lat, 7), "lon": round(lon, 7)})
    policies = {policy.policy_id: policy for policy in PAPER_POLICIES}
    specs = [policies[name] for name, _ in _POLICIES]
    gateway_fields = ("fixed_imgsz", "use_thermal_gov", "use_queue_gov", "use_early_exit", "use_thread_cap")
    gateway = {field: getattr(specs[0], field) for field in gateway_fields}
    if any(getattr(specs[1], field) != value for field, value in gateway.items()):
        raise ValueError("Compared policies must use identical gateway settings")
    runs = [_run_replay(spec, label, reports, base, energy) for spec, (_, label) in zip(specs, _POLICIES, strict=True)]
    _check_comparison(runs, reports[_FEATURED_REPORT - 1]["arrival_s"], energy)
    return {
        "schema_version": 1,
        "scenario_id": _SCENARIO,
        "seed": _SEED,
        "district": "District 1, Ho Chi Minh City",
        "base": _pose(base, energy.full_battery_pct),
        "service_radius_m": FLEET.service_radius_m,
        "return_reserve_pct": energy.reserve_pct,
        "swap_threshold_pct": energy.swap_below_pct,
        "gateway": {"mode": "simulated", **gateway},
        "featured_report_id": _FEATURED_REPORT,
        "reports": reports,
        "duration_s": max(run["events"][-1]["t_s"] for run in runs),
        "runs": runs,
    }
