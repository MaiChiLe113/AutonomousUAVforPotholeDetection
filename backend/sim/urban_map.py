"""District 1 Ho Chi Minh City OpenStreetMap road-node sampler & urban workload generators.

Fetches real drivable road-network nodes within the 2 km service radius of `(10.7769, 106.7009)`
from the OpenStreetMap Overpass API once and caches them in `backend/data/hcmc_d1_roads.json`.
If offline and no cache exists, falls back to exact area-uniform radial sampling (`sqrt(u)`).
"""

from __future__ import annotations

import json
import math
import random
from pathlib import Path

import httpx

from config import FLEET, PATHS, FleetConfig
from sim.energy import destination, haversine_m

DEFAULT_OSM_CACHE = PATHS.data_dir / "hcmc_d1_roads.json"
_OSM_MAP_URL = "https://api.openstreetmap.org/api/0.6/map"
_DRIVABLE_HIGHWAYS = {"trunk", "primary", "secondary", "tertiary", "unclassified", "residential"}
_ROAD_NODES_MEMO: dict[str, tuple[list[tuple[float, float]], str]] = {}


def fetch_and_cache_osm_roads(
    base: tuple[float, float] = (FLEET.base_lat, FLEET.base_lon),
    *,
    radius_m: float = 1_900.0,
    min_dist_m: float = 150.0,
    cache_path: Path = DEFAULT_OSM_CACHE,
    timeout_s: float = 25.0,
) -> list[tuple[float, float]]:
    """Fetch real OSM drivable road nodes around `base` via tiled OSM 0.6 map API and cache them."""
    dlat = radius_m / 111_320.0
    dlon = radius_m / (111_320.0 * math.cos(math.radians(base[0])))
    s, w, n, e = base[0] - dlat, base[1] - dlon, base[0] + dlat, base[1] + dlon

    # Tile the 3.8 km x 3.8 km district into a 3x3 grid to stay comfortably below OSM's per-request node cap.
    grid = 3
    lat_edges = [s + (n - s) * i / grid for i in range(grid + 1)]
    lon_edges = [w + (e - w) * j / grid for j in range(grid + 1)]

    nodes: list[tuple[float, float]] = []
    seen: set[tuple[int, int]] = set()
    headers = {"Accept": "application/json", "User-Agent": "cos40007-uav-research/0.1"}

    with httpx.Client(timeout=timeout_s, headers=headers) as client:
        for i in range(grid):
            for j in range(grid):
                bbox = f"{lon_edges[j]:.5f},{lat_edges[i]:.5f},{lon_edges[j + 1]:.5f},{lat_edges[i + 1]:.5f}"
                res = client.get(_OSM_MAP_URL, params={"bbox": bbox})
                if res.status_code != 200:
                    continue
                payload = res.json()
                node_coords: dict[int, tuple[float, float]] = {}
                road_node_ids: set[int] = set()
                for el in payload.get("elements", []):
                    etype = el.get("type")
                    if etype == "node":
                        node_coords[int(el["id"])] = (float(el["lat"]), float(el["lon"]))
                    elif etype == "way":
                        hw = (el.get("tags") or {}).get("highway")
                        if hw in _DRIVABLE_HIGHWAYS:
                            for nid in el.get("nodes", []):
                                road_node_ids.add(int(nid))
                for nid in road_node_ids:
                    pt = node_coords.get(nid)
                    if pt is None:
                        continue
                    d = haversine_m(base, pt)
                    if not (min_dist_m <= d <= radius_m):
                        continue
                    # Deduplicate on a ~30 m grid for balanced spatial road density.
                    key = (round(pt[0] * 3500), round(pt[1] * 3500))
                    if key in seen:
                        continue
                    seen.add(key)
                    nodes.append((round(pt[0], 6), round(pt[1], 6)))

    if len(nodes) < 20:
        raise RuntimeError(f"Too few OSM road nodes returned ({len(nodes)})")

    nodes.sort()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    out = {
        "source": "OpenStreetMap API v0.6",
        "district": "District 1, Ho Chi Minh City",
        "base": [base[0], base[1]],
        "min_dist_m": min_dist_m,
        "max_dist_m": radius_m,
        "count": len(nodes),
        "nodes": [[lat, lon] for lat, lon in nodes],
    }
    cache_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    return nodes


def load_road_nodes(
    cache_path: Path = DEFAULT_OSM_CACHE,
    *,
    base: tuple[float, float] = (FLEET.base_lat, FLEET.base_lon),
    min_dist_m: float = 150.0,
    max_dist_m: float = 1_900.0,
    allow_fetch: bool = False,
) -> tuple[list[tuple[float, float]], str]:
    """Load cached OSM road nodes; optionally fetch once, else return area-uniform fallback nodes."""
    if cache_path.is_file():
        memo_key = str(cache_path.resolve())
        cached = _ROAD_NODES_MEMO.get(memo_key)
        if cached is not None:
            return list(cached[0]), cached[1]
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        nodes = [(float(pt[0]), float(pt[1])) for pt in data.get("nodes", [])]
        if nodes:
            src = str(data.get("source", "osm_cache"))
            _ROAD_NODES_MEMO[memo_key] = (list(nodes), src)
            return nodes, src

    if allow_fetch:
        try:
            nodes = fetch_and_cache_osm_roads(base, radius_m=max_dist_m, min_dist_m=min_dist_m, cache_path=cache_path)
            return nodes, "OpenStreetMap Overpass API"
        except Exception:
            pass

    # Deterministic area-uniform 2D disk fallback (r = sqrt(u * (R^2 - r0^2) + r0^2)).
    rng = random.Random(20261122)
    r0_sq = min_dist_m**2
    r1_sq = max_dist_m**2
    fallback = []
    for _ in range(600):
        r = math.sqrt(rng.random() * (r1_sq - r0_sq) + r0_sq)
        brg = rng.uniform(0.0, 360.0)
        lat, lon = destination(base, brg, r)
        fallback.append((round(lat, 6), round(lon, 6)))
    return fallback, "area_uniform_fallback"


def generate_urban_arrivals(
    *,
    workload: str,
    seed: int,
    n_reports: int,
    span_s: float = 180.0,
    interval_s: float | None = None,
    fleet_cfg: FleetConfig = FLEET,
    cache_path: Path = DEFAULT_OSM_CACHE,
    n_clusters: int = 3,
    cluster_radius_m: float = 350.0,
) -> list[tuple[float, float, float]]:
    """Generate `(arrival_offset_s, lat, lon)` tuples along real District 1 OSM roads.

    Supported workloads:
      - `light`: evenly spaced arrivals (`interval_s`, default 240 s) uniformly sampled from OSM road nodes.
      - `osm_uniform_burst`: burst of `n_reports` over `span_s` sampled uniformly across District 1 OSM nodes.
      - `osm_clustered_storm`: post-rainstorm arterial hotspots (`n_clusters` anchor road nodes with
        nearby road vertices within `cluster_radius_m`), exercising multi-stop batching & mid-route insertion.
    """
    base = (fleet_cfg.base_lat, fleet_cfg.base_lon)
    nodes, _ = load_road_nodes(
        cache_path,
        base=base,
        min_dist_m=150.0,
        max_dist_m=min(1_900.0, fleet_cfg.service_radius_m - 100.0),
    )
    rng = random.Random(seed)

    if workload == "light":
        step = 240.0 if interval_s is None else interval_s
        offsets = [i * step for i in range(n_reports)]
    else:
        offsets = sorted(rng.uniform(0.0, span_s) for _ in range(n_reports))

    if workload in ("osm_clustered_storm", "osm_tropical_sustained"):
        anchors = rng.sample(nodes, k=min(max(1, n_clusters), len(nodes)))
        clusters: list[list[tuple[float, float]]] = []
        for anchor in anchors:
            near = [pt for pt in nodes if haversine_m(anchor, pt) <= cluster_radius_m]
            clusters.append(near if len(near) >= 3 else [anchor])
        coords: list[tuple[float, float]] = []
        for idx in range(n_reports):
            if rng.random() < 0.85:
                pool = clusters[idx % len(clusters)]
                coords.append(rng.choice(pool))
            else:
                coords.append(rng.choice(nodes))
    else:
        coords = [rng.choice(nodes) for _ in range(n_reports)]

    return [(round(off, 3), pt[0], pt[1]) for off, pt in zip(offsets, coords, strict=True)]


if __name__ == "__main__":
    pts = fetch_and_cache_osm_roads()
    print(f"Cached {len(pts)} real District 1 HCMC road nodes -> {DEFAULT_OSM_CACHE}")
