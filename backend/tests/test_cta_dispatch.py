from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.services.allocators import CTADispatchAllocator
from app.services.dispatcher import InspectionTask, TaskStatus
from app.services.fleet import DroneState, DroneStatus
from config import ENERGY, FLEET
from edge.thermal_model import GatewayQueueSimulator
from sim.energy import estimate, haversine_m, phase_power_watts
from sim.urban_map import DEFAULT_OSM_CACHE, generate_urban_arrivals, load_road_nodes


def test_multirotor_power_model_matches_mavic3e_anchors_and_early_exit_saves_energy():
    cfg_m = replace(ENERGY, power_model="multirotor")
    p_hover = phase_power_watts("hover", cfg=cfg_m)
    p_cruise = phase_power_watts("outbound", cfg=cfg_m)
    p_climb = phase_power_watts("climb", cfg=cfg_m)
    p_desc = phase_power_watts("descent", cfg=cfg_m)

    # 77 Wh / (38/60 h) ~= 121.58 W hover; 77 Wh / (45/60 h) ~= 102.67 W cruise.
    assert p_hover == pytest.approx(121.58, abs=0.2)
    assert p_cruise == pytest.approx(102.67, abs=0.2)
    assert p_climb > p_hover > p_cruise
    assert p_desc < p_hover

    route = [
        {"lat": FLEET.base_lat, "lon": FLEET.base_lon, "alt": 30.0, "action": "takeoff"},
        {"lat": 10.7850, "lon": 106.7060, "alt": 30.0, "action": "fly"},
        *[
            {"lat": 10.7850 + 0.0002 * (k % 3), "lon": 106.7060 + 0.0002 * (k // 3), "alt": 30.0, "action": "survey"}
            for k in range(8)
        ],
    ]
    full_est = estimate(route, cfg=cfg_m, extra_survey_dwell_s=12.0, max_survey_waypoints_per_stop=8)
    early_est = estimate(route, cfg=cfg_m, extra_survey_dwell_s=3.0, max_survey_waypoints_per_stop=2)

    assert early_est.duration_s < full_est.duration_s
    assert early_est.battery_used_pct < full_est.battery_used_pct


def test_urban_map_loads_real_hcmc_osm_roads_and_generates_all_workloads():
    nodes, src = load_road_nodes(DEFAULT_OSM_CACHE)
    assert len(nodes) >= 100
    base = (FLEET.base_lat, FLEET.base_lon)
    for pt in nodes[:50]:
        d = haversine_m(base, pt)
        assert 140.0 <= d <= 2_000.0

    for wl in ("light", "osm_uniform_burst", "osm_clustered_storm"):
        arr = generate_urban_arrivals(workload=wl, seed=100, n_reports=15, span_s=180.0)
        assert len(arr) == 15
        assert arr == sorted(arr, key=lambda item: item[0])
        for _, lat, lon in arr:
            assert haversine_m(base, (lat, lon)) <= FLEET.service_radius_m
    assert "OpenStreetMap" in src or src == "area_uniform_fallback"


def test_cta_dispatch_avoids_swap_cliff_when_another_drone_has_headroom(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'cta_test.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    local = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    t0 = datetime(2026, 11, 22, 10, 0, tzinfo=UTC)
    # Drone 1 is at 65% SoC (one ~10% trip pushes it to ~55% -> crosses <60% swap cliff -> 120s penalty).
    # Drone 2 is at 100% SoC at the same base (stays at ~90% -> no swap cliff!).
    base_args = (FLEET.base_lat, FLEET.base_lon, 0.0)
    fleet = [
        DroneState("sim-uav-1", DroneStatus.idle, *base_args, 65.0, *base_args, t0, 0.0),
        DroneState("sim-uav-2", DroneStatus.idle, *base_args, 100.0, *base_args, t0, 0.0),
    ]
    task = InspectionTask(
        task_id=1,
        lat=10.7850,
        lon=106.7060,
        status=TaskStatus.queued,
        created_at=t0,
        queued_at=t0,
        report_ids=[1],
    )
    gw = GatewayQueueSimulator()
    ecfg = replace(ENERGY, power_model="multirotor")

    with local() as db:
        cta_swap = CTADispatchAllocator(use_swap_pricing=True)
        bids_swap = cta_swap.allocate_with_gateway(db, [task], fleet, t0, gateway=gw, sim_origin=t0, energy_cfg=ecfg)
        assert len(bids_swap) == 1
        assert bids_swap[0].drone_id == "sim-uav-2"

        # Without swap pricing, order tie-break / equal arrival picks sim-uav-1 first.
        cta_noswap = CTADispatchAllocator(use_swap_pricing=False)
        bids_noswap = cta_noswap.allocate_with_gateway(
            db, [task], fleet, t0, gateway=gw, sim_origin=t0, energy_cfg=ecfg
        )
        assert len(bids_noswap) == 1
        assert bids_noswap[0].drone_id == "sim-uav-1"
