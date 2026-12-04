"""Networked Raspberry Pi 3 Model B V1.2 shared edge gateway worker & HIL client."""

from __future__ import annotations

import argparse
import base64
import hashlib
import logging
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI
from pydantic import BaseModel

from config import (
    DATA,
    EDGE_WORKER,
    MOCK,
    THERMAL_EDGE,
    UAV,
    EdgeWorkerConfig,
    MockConfig,
    ThermalEdgeConfig,
    UavConfig,
)
from edge.benchmark import _build_runner, read_pi_telemetry
from sim.mock_flight import edge_results

log = logging.getLogger(__name__)
_ORIG_HTTPX_POST = httpx.post


class InferRequest(BaseModel):
    frame_id: str
    image_b64: str
    pose: dict[str, float]
    image_size: tuple[int, int] = UAV.camera_resolution
    imgsz: int | None = None
    adaptive: bool = False
    num_threads: int | None = None


@dataclass(frozen=True)
class SurveyOrbitResult:
    detections: list[dict]
    frames_used: int
    total_latency_ms: float
    total_queue_wait_ms: float
    imgsz_history: tuple[int, ...]
    peak_temp_c: float | None
    early_exited: bool
    confirmed: bool
    frame_records: tuple[dict[str, Any], ...] = ()


class AdaptiveEdgePolicy:
    """Thermal-, backlog-, and confidence-aware resolution & early-exit controller for shared edge HIL."""

    def __init__(self, cfg: ThermalEdgeConfig = THERMAL_EDGE) -> None:
        self.cfg = cfg

    def choose_imgsz(
        self,
        *,
        temp_c: float | None,
        queue_depth: int,
        use_thermal_gov: bool = True,
        use_queue_gov: bool | None = None,
        default_imgsz: int | None = None,
    ) -> int:
        base = default_imgsz or self.cfg.default_imgsz
        q_gov = use_thermal_gov if use_queue_gov is None else use_queue_gov
        if use_thermal_gov and temp_c is not None and temp_c >= self.cfg.t_warn_c:
            return self.cfg.fast_imgsz
        if q_gov and queue_depth >= self.cfg.queue_stepdown_depth:
            return self.cfg.fast_imgsz
        return base

    def choose_threads(
        self,
        *,
        temp_c: float | None,
        use_thermal_gov: bool = True,
        use_thread_cap: bool = True,
    ) -> int:
        """Select 2-thread CPU power cap when SoC temperature reaches `t_thread_cap_c`."""
        if use_thermal_gov and use_thread_cap and temp_c is not None and temp_c >= self.cfg.t_thread_cap_c:
            return self.cfg.thermal_cap_threads
        return self.cfg.default_threads

    def should_escalate(
        self,
        detections: list[dict],
        *,
        current_imgsz: int,
        temp_c: float | None,
        queue_depth: int,
        use_thermal_gov: bool = True,
        use_queue_gov: bool | None = None,
    ) -> bool:
        """Escalate an ambiguous low-res frame to high-res only when thermal & queue headroom allow."""
        if current_imgsz >= self.cfg.default_imgsz:
            return False
        q_gov = use_thermal_gov if use_queue_gov is None else use_queue_gov
        if use_thermal_gov and temp_c is not None and temp_c >= self.cfg.t_warn_c:
            return False
        if q_gov and queue_depth >= self.cfg.queue_stepdown_depth:
            return False
        if not detections:
            return False
        top_conf = max(float(d.get("confidence", 0.0)) for d in detections)
        return self.cfg.triage_low_conf <= top_conf < self.cfg.early_exit_conf

    def count_strong_hits(self, detections: list[dict]) -> int:
        return 1 if any(float(d.get("confidence", 0.0)) >= self.cfg.early_exit_conf for d in detections) else 0

    def should_early_exit(self, *, strong_hits: int, frames_seen: int, use_early_exit: bool = True) -> bool:
        if not use_early_exit:
            return False
        if frames_seen >= self.cfg.max_survey_frames:
            return True
        return strong_hits >= self.cfg.early_exit_min_hits


def _normalize_cls(raw_cls: Any, *, strict_classes: bool = False) -> str | None:
    cls_str = str(raw_cls)
    if cls_str in DATA.classes:
        return cls_str
    return None if strict_classes else "D40"


def _normalize_detections(
    raw: Any,
    *,
    frame_id: str,
    pose: dict[str, float],
    image_size: tuple[int, int],
    deployment: str,
    model_version: str,
    strict_classes: bool = False,
) -> list[dict]:
    if not raw:
        return []
    out: list[dict] = []
    for item in raw:
        if isinstance(item, dict) and {"cls", "confidence", "box_xyxy"} <= set(item):
            norm_cls = _normalize_cls(item["cls"], strict_classes=strict_classes)
            if norm_cls is None:
                continue
            out.append(
                {
                    "frame_id": item.get("frame_id", frame_id),
                    "cls": norm_cls,
                    "confidence": float(item["confidence"]),
                    "box_xyxy": [float(v) for v in item["box_xyxy"]],
                    "model_version": str(item.get("model_version", model_version)),
                    "deployment": str(item.get("deployment", deployment)),
                    "pose": item.get("pose", pose),
                    "image_size": list(item.get("image_size", image_size)),
                }
            )
    return out


def create_worker_app(
    *,
    package_path: Path | None = None,
    package_320: Path | None = None,
    package_640: Path | None = None,
    infer_fn: Callable[[Path], Any] | None = None,
    infer_fns: dict[int, Callable[[Path], Any]] | None = None,
    deployment: str = EDGE_WORKER.pi_deployment,
    model_version: str = MOCK.model_version,
    imgsz: int = 640,
    prefer_ncnn: bool = False,
    strict_classes: bool = EDGE_WORKER.strict_classes,
    thermal_cfg: ThermalEdgeConfig = THERMAL_EDGE,
    telemetry_fn: Callable[[], dict[str, Any]] | None = None,
) -> FastAPI:
    """Create the shared ground-station HTTP edge gateway app for Raspberry Pi 3 Model B V1.2.

    Supports preloading both 320 px and 640 px NCNN models, serializes inference through a FIFO
    execution lock to expose true queueing contention (`queue_depth`, `queue_wait_ms`), and reports
    live SoC temperature, CPU frequency, and throttling flags.
    """
    app = FastAPI(title="Pi Shared Edge Gateway Worker", version="0.2.0")
    policy = AdaptiveEdgePolicy(thermal_cfg)
    read_tel = telemetry_fn or read_pi_telemetry

    runners: dict[tuple[int, int], Callable[[Path], Any]] = {}
    if infer_fns:
        for res_px, fn_val in infer_fns.items():
            runners[(int(res_px), thermal_cfg.default_threads)] = fn_val
    pkg_by_size: dict[int, Path] = {}
    if package_320 is not None:
        pkg_by_size[320] = package_320
    if package_640 is not None:
        pkg_by_size[640] = package_640
    if package_path is not None and imgsz not in pkg_by_size:
        pkg_by_size[imgsz] = package_path

    # Preload multi-resolution + thread-capped packages so switching 320/640 or 4T/2T/1T has zero reload stall.
    if infer_fn is None:
        for res_px, pkg in list(pkg_by_size.items()):
            if not pkg.exists():
                continue
            thread_variants = [thermal_cfg.default_threads]
            if res_px <= 320:
                for cap_t in (thermal_cfg.thermal_cap_threads, 1):
                    if cap_t not in thread_variants:
                        thread_variants.append(cap_t)
            for n_thr in thread_variants:
                if (res_px, n_thr) not in runners:
                    runners[(res_px, n_thr)] = _build_runner(
                        pkg, "cpu", res_px, prefer_ncnn=prefer_ncnn, num_threads=n_thr
                    )

    infer_lock = threading.Lock()
    state_lock = threading.Lock()
    in_flight = [0]

    def _get_runner(target_imgsz: int, target_threads: int) -> Callable[[Path], Any]:
        if (target_imgsz, target_threads) in runners:
            return runners[(target_imgsz, target_threads)]
        if (target_imgsz, thermal_cfg.default_threads) in runners:
            return runners[(target_imgsz, thermal_cfg.default_threads)]
        if infer_fn is not None:
            return infer_fn
        pkg = pkg_by_size.get(target_imgsz) or package_path
        if pkg is None:
            raise RuntimeError(f"No model package configured for imgsz={target_imgsz}")
        runners[(target_imgsz, target_threads)] = _build_runner(
            pkg, "cpu", target_imgsz, prefer_ncnn=prefer_ncnn, num_threads=target_threads
        )
        return runners[(target_imgsz, target_threads)]

    @app.get("/health")
    def health() -> dict[str, Any]:
        tel = read_tel()
        with state_lock:
            q_depth = in_flight[0]
        return {
            "status": "ok",
            "deployment": deployment,
            "model_version": model_version,
            "loaded_imgsz": sorted({sz for sz, _ in runners}) if runners else [imgsz],
            "loaded_threads": sorted({thr for _, thr in runners}) if runners else [thermal_cfg.default_threads],
            "queue_depth": q_depth,
            "temp_c": tel["temp_c"],
            "cpu_freq_mhz": tel["cpu_freq_mhz"],
            "throttled_hex": tel["throttled_hex"],
            "rss_mb": tel["rss_mb"],
        }

    @app.post("/infer")
    def infer(body: InferRequest) -> dict[str, Any]:
        image_bytes = base64.b64decode(body.image_b64)
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
            tmp.write(image_bytes)
            tmp_path = Path(tmp.name)

        t_arrive = time.perf_counter()
        with state_lock:
            in_flight[0] += 1
            q_depth_at_arrival = max(0, in_flight[0] - 1)

        try:
            with infer_lock:
                t_exec_start = time.perf_counter()
                queue_wait_ms = round((t_exec_start - t_arrive) * 1000.0, 3)
                pre_tel = read_tel()
                if body.adaptive and body.imgsz is None:
                    chosen_imgsz = policy.choose_imgsz(
                        temp_c=pre_tel["temp_c"],
                        queue_depth=q_depth_at_arrival,
                        use_thermal_gov=True,
                        default_imgsz=imgsz,
                    )
                else:
                    chosen_imgsz = body.imgsz or imgsz
                if body.num_threads is not None and body.num_threads > 0:
                    chosen_threads = int(body.num_threads)
                elif body.adaptive:
                    chosen_threads = policy.choose_threads(
                        temp_c=pre_tel["temp_c"],
                        use_thermal_gov=True,
                        use_thread_cap=True,
                    )
                else:
                    chosen_threads = thermal_cfg.default_threads
                fn = _get_runner(chosen_imgsz, chosen_threads)
                raw = fn(tmp_path)
                inference_ms = round((time.perf_counter() - t_exec_start) * 1000.0, 3)
                post_tel = read_tel()
        finally:
            with state_lock:
                in_flight[0] = max(0, in_flight[0] - 1)
                q_depth_after = in_flight[0]
            tmp_path.unlink(missing_ok=True)

        detections = _normalize_detections(
            raw,
            frame_id=body.frame_id,
            pose=body.pose,
            image_size=body.image_size,
            deployment=deployment,
            model_version=model_version,
            strict_classes=strict_classes,
        )
        return {
            "frame_id": body.frame_id,
            "latency_ms": inference_ms,
            "inference_ms": inference_ms,
            "queue_wait_ms": queue_wait_ms,
            "total_ms": round(inference_ms + queue_wait_ms, 3),
            "imgsz_used": chosen_imgsz,
            "threads_used": chosen_threads,
            "queue_depth": q_depth_after,
            "temp_c": post_tel["temp_c"],
            "cpu_freq_mhz": post_tel["cpu_freq_mhz"],
            "throttled_hex": post_tel["throttled_hex"],
            "rss_mb": post_tel["rss_mb"],
            "deployment": deployment,
            "model_version": model_version,
            "detections": detections,
        }

    return app


class EdgeWorkerClient:
    """Ground-station HIL client: routes drone frames to the shared Pi worker with logged fallback."""

    def __init__(
        self,
        cfg: EdgeWorkerConfig = EDGE_WORKER,
        mock_cfg: MockConfig = MOCK,
        uav_cfg: UavConfig = UAV,
        *,
        shared_gateway: bool = False,
    ) -> None:
        self.cfg = cfg
        self.mock_cfg = mock_cfg
        self.uav_cfg = uav_cfg
        self.shared_gateway = shared_gateway
        self.measured_latency_ms: float = float(cfg.fallback_latency_ms)
        self.last_telemetry: dict[str, Any] = {
            "temp_c": None,
            "cpu_freq_mhz": None,
            "throttled_hex": None,
            "queue_depth": 0,
            "queue_wait_ms": 0.0,
            "imgsz_used": None,
        }
        self._http_client: httpx.Client | None = None

    def _get_http_client(self) -> httpx.Client:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.Client(
                base_url=self.cfg.worker_url.rstrip("/"),
                timeout=max(self.cfg.timeout_s, 30.0),
                trust_env=False,
            )
        return self._http_client

    def close(self) -> None:
        if self._http_client is not None and not self._http_client.is_closed:
            self._http_client.close()
        self._http_client = None

    def survey_dwell_s(self) -> float:
        """Per-waypoint survey dwell in simulated seconds derived from measured Pi latency."""
        return round(self.measured_latency_ms / 1000.0, 3)

    def _sampled_mock_latency_ms(self, key: str) -> float:
        digest = hashlib.sha256(key.encode()).digest()
        unit = int.from_bytes(digest[:8], "big") / 2**64
        offset = (unit * 2.0 - 1.0) * self.cfg.latency_jitter_ms
        return round(max(1.0, self.measured_latency_ms + offset), 2)

    def _post_infer(
        self,
        payload: dict[str, Any],
        *,
        client: Any | None = None,
    ) -> dict[str, Any]:
        url = f"{self.cfg.worker_url.rstrip('/')}/infer"
        timeout_s = max(self.cfg.timeout_s, 30.0)
        use_monkeypatched_post = client is None and httpx.post is not _ORIG_HTTPX_POST
        active_client = client if client is not None else (None if use_monkeypatched_post else self._get_http_client())
        last_exc: Exception | None = None
        res = None
        for attempt in range(3):
            try:
                if active_client is not None:
                    res = active_client.post("/infer", json=payload)
                else:
                    res = httpx.post(url, json=payload, timeout=timeout_s)
                break
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt == 2:
                    raise
                log.warning("Transient HTTP transport error on %s (retry %d/2): %s", url, attempt + 1, exc)
                time.sleep(0.25 * (attempt + 1))
        assert res is not None or last_exc is not None
        res.raise_for_status()
        data = dict(res.json())
        self.measured_latency_ms = float(data["latency_ms"])
        self.last_telemetry = {
            "temp_c": data.get("temp_c"),
            "cpu_freq_mhz": data.get("cpu_freq_mhz"),
            "throttled_hex": data.get("throttled_hex"),
            "queue_depth": int(data.get("queue_depth", 0) or 0),
            "queue_wait_ms": float(data.get("queue_wait_ms", 0.0) or 0.0),
            "imgsz_used": data.get("imgsz_used"),
        }
        return data

    def infer_mission(
        self,
        drone_id: str,
        report_detections: list[dict],
        target: tuple[float, float],
        altitude_m: float | None = None,
        *,
        frame_path: Path | None = None,
        client: Any | None = None,
        imgsz: int | None = None,
        adaptive: bool = False,
    ) -> tuple[list[dict], float]:
        """Run mission edge detection; routes to Pi worker when configured and falls back with a warning."""
        alt = float(altitude_m if altitude_m is not None else self.uav_cfg.default_altitude_m)
        pose = {"lat": target[0], "lon": target[1], "altitude_m": alt, "heading_deg": 0.0}
        key = f"{drone_id}:{target[0]:.6f},{target[1]:.6f}"

        has_endpoint = bool(self.cfg.worker_url) or client is not None
        use_pi = has_endpoint and (
            self.shared_gateway or self.cfg.shared_gateway or drone_id == self.cfg.pi_drone_id
        )
        if use_pi:
            img_bytes = frame_path.read_bytes() if frame_path and frame_path.is_file() else b"\xff\xd8\xff\xd9"
            payload: dict[str, Any] = {
                "frame_id": f"hil-{hashlib.sha256(key.encode()).hexdigest()[:8]}",
                "image_b64": base64.b64encode(img_bytes).decode("ascii"),
                "pose": pose,
                "image_size": list(self.uav_cfg.camera_resolution),
                "imgsz": imgsz,
                "adaptive": adaptive,
            }
            try:
                data = self._post_infer(payload, client=client)
                return list(data.get("detections", [])), self.measured_latency_ms
            except Exception as exc:
                log.warning("Pi edge worker unreachable for %s (%s); falling back to mock edge", drone_id, exc)

        fallback_dets = edge_results(
            report_detections,
            target,
            altitude_m=alt,
            cfg=self.mock_cfg,
            uav=self.uav_cfg,
        )
        return fallback_dets, self._sampled_mock_latency_ms(key)

    def infer_survey_orbit(
        self,
        drone_id: str,
        frame_paths: list[Path],
        target: tuple[float, float],
        altitude_m: float | None = None,
        *,
        policy: AdaptiveEdgePolicy | None = None,
        use_thermal_gov: bool = True,
        use_early_exit: bool = True,
        use_thread_cap: bool = True,
        fixed_imgsz: int | None = None,
        client: Any | None = None,
    ) -> SurveyOrbitResult:
        """Execute a multi-waypoint survey orbit against the shared Pi worker with adaptive resolution & early-exit."""
        pol = policy or AdaptiveEdgePolicy()
        alt = float(altitude_m if altitude_m is not None else self.uav_cfg.default_altitude_m)
        pose = {"lat": target[0], "lon": target[1], "altitude_m": alt, "heading_deg": 0.0}

        all_dets: list[dict] = []
        imgsz_hist: list[int] = []
        frame_records: list[dict[str, Any]] = []
        total_lat_ms = 0.0
        total_q_ms = 0.0
        peak_temp: float | None = None
        detect_hits = 0
        strong_hits = 0
        early_exited = False

        max_frames = min(len(frame_paths), pol.cfg.max_survey_frames)
        for idx in range(max_frames):
            chosen_imgsz = (
                fixed_imgsz
                if fixed_imgsz is not None
                else pol.choose_imgsz(
                    temp_c=self.last_telemetry.get("temp_c"),
                    queue_depth=int(self.last_telemetry.get("queue_depth", 0) or 0),
                    use_thermal_gov=use_thermal_gov,
                )
            )
            chosen_threads = pol.choose_threads(
                temp_c=self.last_telemetry.get("temp_c"),
                use_thermal_gov=use_thermal_gov,
                use_thread_cap=use_thread_cap,
            )
            img_bytes = frame_paths[idx].read_bytes()
            payload = {
                "frame_id": f"orbit-{drone_id}-{idx + 1:02d}",
                "image_b64": base64.b64encode(img_bytes).decode("ascii"),
                "pose": pose,
                "image_size": list(self.uav_cfg.camera_resolution),
                "imgsz": chosen_imgsz,
                "num_threads": chosen_threads,
                "adaptive": (fixed_imgsz is None and use_thermal_gov),
            }
            data = self._post_infer(payload, client=client)
            dets = list(data.get("detections", []))
            lat_ms = float(data.get("latency_ms", 0.0))
            q_ms = float(data.get("queue_wait_ms", 0.0))
            used_sz = int(data.get("imgsz_used", chosen_imgsz))
            used_thr = int(data.get("threads_used", chosen_threads))
            total_lat_ms += lat_ms
            total_q_ms += q_ms
            imgsz_hist.append(used_sz)
            temp = data.get("temp_c")
            if temp is not None:
                peak_temp = float(temp) if peak_temp is None else max(peak_temp, float(temp))
            frame_records.append(
                {
                    "t_mono": time.monotonic(),
                    "frame_id": payload["frame_id"],
                    "imgsz": used_sz,
                    "threads_used": used_thr,
                    "latency_ms": lat_ms,
                    "queue_wait_ms": q_ms,
                    "queue_depth": int(data.get("queue_depth", 0) or 0),
                    "temp_c": temp,
                    "cpu_freq_mhz": data.get("cpu_freq_mhz"),
                    "throttled_hex": data.get("throttled_hex"),
                    "rss_mb": data.get("rss_mb"),
                    "detections": len(dets),
                    "top_conf": round(max((float(d.get("confidence", 0.0)) for d in dets), default=0.0), 4),
                    "escalated": False,
                }
            )

            # Two-stage escalation on ambiguous 320 px detections when thermal/queue headroom permits.
            if fixed_imgsz is None and pol.should_escalate(
                dets,
                current_imgsz=used_sz,
                temp_c=temp,
                queue_depth=int(data.get("queue_depth", 0) or 0),
                use_thermal_gov=use_thermal_gov,
            ):
                esc_payload = dict(
                    payload,
                    frame_id=f"orbit-{drone_id}-{idx + 1:02d}-esc",
                    imgsz=pol.cfg.default_imgsz,
                    num_threads=pol.cfg.default_threads,
                    adaptive=False,
                )
                esc_data = self._post_infer(esc_payload, client=client)
                dets = list(esc_data.get("detections", []))
                esc_lat_ms = float(esc_data.get("latency_ms", 0.0))
                esc_q_ms = float(esc_data.get("queue_wait_ms", 0.0))
                esc_sz = int(esc_data.get("imgsz_used", pol.cfg.default_imgsz))
                esc_thr = int(esc_data.get("threads_used", pol.cfg.default_threads))
                total_lat_ms += esc_lat_ms
                total_q_ms += esc_q_ms
                imgsz_hist.append(esc_sz)
                esc_temp = esc_data.get("temp_c")
                if esc_temp is not None:
                    peak_temp = float(esc_temp) if peak_temp is None else max(peak_temp, float(esc_temp))
                frame_records.append(
                    {
                        "t_mono": time.monotonic(),
                        "frame_id": esc_payload["frame_id"],
                        "imgsz": esc_sz,
                        "threads_used": esc_thr,
                        "latency_ms": esc_lat_ms,
                        "queue_wait_ms": esc_q_ms,
                        "queue_depth": int(esc_data.get("queue_depth", 0) or 0),
                        "temp_c": esc_temp,
                        "cpu_freq_mhz": esc_data.get("cpu_freq_mhz"),
                        "throttled_hex": esc_data.get("throttled_hex"),
                        "rss_mb": esc_data.get("rss_mb"),
                        "detections": len(dets),
                        "top_conf": round(max((float(d.get("confidence", 0.0)) for d in dets), default=0.0), 4),
                        "escalated": True,
                    }
                )

            all_dets.extend(dets)
            if dets:
                detect_hits += 1
            strong_hits += pol.count_strong_hits(dets)
            if pol.should_early_exit(strong_hits=strong_hits, frames_seen=idx + 1, use_early_exit=use_early_exit):
                early_exited = (idx + 1) < max_frames
                break

        return SurveyOrbitResult(
            detections=all_dets,
            frames_used=len(imgsz_hist),
            total_latency_ms=round(total_lat_ms, 3),
            total_queue_wait_ms=round(total_q_ms, 3),
            imgsz_history=tuple(imgsz_hist),
            peak_temp_c=peak_temp,
            early_exited=early_exited,
            confirmed=(detect_hits >= pol.cfg.early_exit_min_hits),
            frame_records=tuple(frame_records),
        )


def main() -> None:
    p = argparse.ArgumentParser(description="Start the Raspberry Pi 3 Model B V1.2 shared HTTP edge gateway worker.")
    p.add_argument("--package", type=Path, default=None, help="Path to single exported NCNN model directory")
    p.add_argument("--package-320", type=Path, default=None, help="Preloaded 320 px NCNN model directory")
    p.add_argument("--package-640", type=Path, default=None, help="Preloaded 640 px NCNN model directory")
    p.add_argument("--host", default=EDGE_WORKER.host, help="Bind host")
    p.add_argument("--port", type=int, default=EDGE_WORKER.port, help="Bind port")
    p.add_argument("--imgsz", type=int, default=640, help="Default inference image size (e.g. 640 or 320)")
    p.add_argument("--deployment", default=EDGE_WORKER.pi_deployment, help="Deployment label")
    p.add_argument("--model-version", default="yolov8n-stock-0.1", help="Model version string")
    p.add_argument("--prefer-ncnn", action="store_true", help="Force bare ncnn runtime instead of Ultralytics")
    p.add_argument(
        "--strict-classes",
        action="store_true",
        help="Reject non-road-defect classes instead of remapping COCO classes to D40 (use with trained weights)",
    )
    a = p.parse_args()

    if a.package is None and a.package_320 is None and a.package_640 is None:
        p.error("Provide --package or at least one of --package-320 / --package-640")

    app = create_worker_app(
        package_path=a.package,
        package_320=a.package_320,
        package_640=a.package_640,
        deployment=a.deployment,
        model_version=a.model_version,
        imgsz=a.imgsz,
        prefer_ncnn=a.prefer_ncnn,
        strict_classes=a.strict_classes,
    )
    uvicorn.run(app, host=a.host, port=a.port)


if __name__ == "__main__":
    main()
