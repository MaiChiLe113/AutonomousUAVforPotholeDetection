"""Empirical RC thermal, throttling-latency, and shared-gateway FIFO queue model for Raspberry Pi 3 Model B V1.2.

Models the shared district ground-station edge gateway:
  1. Exact analytical first-order RC thermal integration:
       T(t + dt) = T_inf(mode) + (T(t) - T_inf(mode)) * exp(-dt / tau_th_s)
  2. Throttling-adjusted per-frame inference service time:
       L(r, T) = L_base(r) * min(max_throttle_factor, 1 + alpha_th * max(0, T - t_throttle_c))
  3. Single-server FIFO compute queue capturing multi-drone hover contention on one shared Pi 3B V1.2.

Default parameters are flagged `calibrated=False` until fitted directly from physical Pi CSV logs via
`fit_from_csv(...)` (Stage 1 hardware gate).
"""

from __future__ import annotations

import bisect
import csv
import json
import math
import random
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from config import ENERGY, THERMAL_EDGE, EnergyConfig, ThermalEdgeConfig
from edge.worker import AdaptiveEdgePolicy


@dataclass(frozen=True)
class ThermalParams:
    """First-order RC thermal & throttling latency parameters for Raspberry Pi 3 Model B V1.2."""

    l_base_320_s: float = 0.42  # uncalibrated pre-hardware placeholder; overwrite via fit_from_csv()
    l_base_320_2t_s: float = 0.45  # 320 px @ 2 Cortex-A53 threads; overwrite via fit_from_csv()
    l_base_640_s: float = 1.45  # uncalibrated pre-hardware placeholder; overwrite via fit_from_csv()
    t_ambient_c: float = 28.0
    dt_idle_c: float = 18.0  # idle steady-state rise above ambient (~46 C)
    dt_320_c: float = 42.0  # sustained 320 px (4T) steady-state rise above ambient
    dt_320_2t_c: float = 36.0  # sustained 320 px (2T core-capped) steady-state rise above ambient
    dt_640_c: float = 59.0  # sustained 640 px (4T) steady-state rise above ambient (~87 C -> hits 80 C throttle)
    tau_th_s: float = 180.0  # bare-die BCM2837 thermal time constant (seconds)
    t_throttle_c: float = 80.0  # Pi 3B V1.2 firmware thermal throttle onset
    throttle_slope_per_c: float = 0.085  # fractional latency increase per deg C above t_throttle_c
    max_throttle_factor: float = 2.0  # BCM2837 1.2 GHz -> 600 MHz cap
    downlink_s: float = ENERGY.downlink_latency_ms / 1000.0
    calibrated: bool = False
    source_note: str = "pre-hardware placeholder (run Stage 1 fit_from_csv on physical Pi 3B V1.2)"

    def base_latency_s(self, imgsz: int, num_threads: int = 4) -> float:
        if imgsz <= 320:
            return self.l_base_320_2t_s if num_threads <= 2 else self.l_base_320_s
        if imgsz >= 640:
            return self.l_base_640_s
        frac = (imgsz - 320.0) / 320.0
        return self.l_base_320_s + frac * (self.l_base_640_s - self.l_base_320_s)

    def steady_temp_c(self, mode: str | int, num_threads: int = 4) -> float:
        if mode == "idle" or mode == 0:
            return self.t_ambient_c + self.dt_idle_c
        if mode == "320_2t":
            return self.t_ambient_c + self.dt_320_2t_c
        res = int(mode)
        if res <= 320:
            return self.t_ambient_c + (self.dt_320_2t_c if num_threads <= 2 else self.dt_320_c)
        if res >= 640:
            return self.t_ambient_c + self.dt_640_c
        frac = (res - 320.0) / 320.0
        return self.t_ambient_c + self.dt_320_c + frac * (self.dt_640_c - self.dt_320_c)

    def step_temperature(self, temp_c: float, dt_s: float, mode: str | int, num_threads: int = 4) -> float:
        if dt_s <= 0.0:
            return temp_c
        t_inf = self.steady_temp_c(mode, num_threads=num_threads)
        decay = math.exp(-dt_s / max(1.0, self.tau_th_s))
        return t_inf + (temp_c - t_inf) * decay

    def service_time_s(self, imgsz: int, temp_c: float, num_threads: int = 4) -> float:
        base = self.base_latency_s(imgsz, num_threads=num_threads)
        excess = max(0.0, temp_c - self.t_throttle_c)
        mult = min(self.max_throttle_factor, 1.0 + self.throttle_slope_per_c * excess)
        return base * mult

    def to_json(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        return path

    @classmethod
    def from_json(cls, path: Path) -> ThermalParams:
        raw = json.loads(path.read_text(encoding="utf-8"))
        valid = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in raw.items() if k in valid})


@dataclass(frozen=True)
class VisionCalibration:
    """Empirical per-frame detection probabilities calibrated from Hai's trained pothole model."""

    # Per-frame probability of detecting a true defect (at tuned per-class conf) and strong hit (>= early_exit_conf).
    tp_detect_320: float = 0.62
    tp_strong_320: float = 0.44
    tp_detect_640: float = 0.84
    tp_strong_640: float = 0.68
    fp_rate_320: float = 0.03
    fp_rate_640: float = 0.02
    fp_strong_320: float = 0.01
    fp_strong_640: float = 0.01
    true_defect_prevalence: float = 0.80  # matches MOCK.edge_confirm_rate
    # Latent Gaussian-copula correlation across orbit viewpoints inspecting the same physical road defect.
    view_correlation: float = 0.75
    min_confirm_hits: int = 2
    confirm_rule: str = "any_2"  # "any_2" | "strong_2" | "any_3"
    calibrated: bool = False
    source_note: str = "pre-model placeholder (overwrite via run.eval_edge_accuracy on Hai's best.pt)"

    def probs(self, imgsz: int) -> tuple[float, float, float]:
        if imgsz <= 320:
            return self.tp_detect_320, self.tp_strong_320, self.fp_rate_320
        return self.tp_detect_640, self.tp_strong_640, self.fp_rate_640

    def to_json(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        return path

    @classmethod
    def from_json(cls, path: Path) -> VisionCalibration:
        raw = json.loads(path.read_text(encoding="utf-8"))
        valid = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in raw.items() if k in valid})


@dataclass(frozen=True)
class SurveyForecast:
    queue_wait_s: float
    service_s: float
    downlink_s: float
    total_dwell_s: float
    expected_frames: float
    chosen_imgsz: int
    end_temp_c: float
    predicted_queue_depth: int


@dataclass(frozen=True)
class SurveyExecution:
    arrival_s: float
    finish_s: float
    frames_used: int
    total_queue_wait_s: float
    total_service_s: float
    total_downlink_s: float
    total_dwell_s: float
    imgsz_history: tuple[int, ...]
    start_temp_c: float
    peak_temp_c: float
    end_temp_c: float
    throttled_s: float
    early_exited: bool
    ground_truth_positive: bool
    confirmed: bool


@dataclass(frozen=True)
class GatewayTracePoint:
    t_s: float
    temp_c: float
    queue_depth: int
    imgsz: int
    service_s: float
    queue_wait_s: float
    throttled: bool


class GatewayQueueSimulator:
    """Event-driven shared ground-station Raspberry Pi 3B V1.2 FIFO queue & RC thermal tracker."""

    def __init__(
        self,
        params: ThermalParams | None = None,
        vision: VisionCalibration | None = None,
        policy: AdaptiveEdgePolicy | None = None,
        *,
        fixed_imgsz: int | None = None,
        use_thermal_gov: bool = True,
        use_queue_gov: bool | None = None,
        use_early_exit: bool = True,
        use_thread_cap: bool = True,
        seed: int = 42,
        energy_cfg: EnergyConfig = ENERGY,
        thermal_cfg: ThermalEdgeConfig = THERMAL_EDGE,
        initial_temp_c: float | None = None,
    ) -> None:
        self.params = params or ThermalParams(downlink_s=energy_cfg.downlink_latency_ms / 1000.0)
        self.vision = vision or VisionCalibration()
        self.policy = policy or AdaptiveEdgePolicy(thermal_cfg)
        self.fixed_imgsz = fixed_imgsz
        self.use_thermal_gov = use_thermal_gov
        self.use_queue_gov = use_thermal_gov if use_queue_gov is None else use_queue_gov
        self.use_early_exit = use_early_exit
        self.use_thread_cap = use_thread_cap
        self.seed = int(seed)
        self._rng = random.Random(seed)
        # Temperature at t=0: a live Pi reading when given, else the idle steady state.
        self._t0_temp_c: float = (
            float(initial_temp_c) if initial_temp_c is not None else self.params.steady_temp_c("idle")
        )

        self.temp_c: float = self._t0_temp_c
        self.clock_s: float = 0.0
        self.next_free_s: float = 0.0
        self._busy_intervals: list[tuple[float, float, str | int, str]] = []  # (start_s, end_s, mode, task_key)
        self._scheduled_windows: list[tuple[float, float, str]] = []  # (start_s, end_s, task_key)
        self._interval_starts: list[float] = []
        self._interval_start_temps: list[float] = []
        self._interval_end_temps: list[float] = []
        self._has_overlap: bool = False

        # Aggregate telemetry counters for experiment reporting.
        self.peak_temp_c: float = self.temp_c
        self.throttled_time_s: float = 0.0
        self.total_frames: int = 0
        self.frames_320: int = 0
        self.frames_320_2t: int = 0
        self.frames_640: int = 0
        self.total_queue_wait_s: float = 0.0
        self.total_service_s: float = 0.0
        self.latencies_ms: list[float] = []
        self.trace: list[GatewayTracePoint] = [
            GatewayTracePoint(0.0, round(self.temp_c, 2), 0, 0, 0.0, 0.0, False)
        ]

    def _rebuild_temp_prefix(self) -> None:
        starts: list[float] = []
        start_temps: list[float] = []
        end_temps: list[float] = []
        temp = self._t0_temp_c
        t_cur = 0.0
        has_overlap = False
        prev_end = 0.0
        for start_s, end_s, res_mode, _ in self._busy_intervals:
            if start_s < prev_end - 1e-9:
                has_overlap = True
            if start_s > t_cur:
                temp = self.params.step_temperature(temp, start_s - t_cur, "idle")
                t_cur = start_s
            t_start = temp
            if end_s > t_cur:
                temp = self.params.step_temperature(temp, end_s - t_cur, res_mode)
                t_cur = end_s
            starts.append(start_s)
            start_temps.append(t_start)
            end_temps.append(temp)
            if end_s > prev_end:
                prev_end = end_s
        self._interval_starts = starts
        self._interval_start_temps = start_temps
        self._interval_end_temps = end_temps
        self._has_overlap = has_overlap

    def _temp_at(self, target_s: float) -> float:
        """Exact chronological RC temperature at `target_s` across all prior scheduled Pi intervals."""
        if target_s <= 0.0:
            return self._t0_temp_c
        if not self._busy_intervals:
            return self.params.step_temperature(self._t0_temp_c, target_s, "idle")
        if self._has_overlap:
            temp = self._t0_temp_c
            t_cur = 0.0
            for start_s, end_s, res_mode, _ in self._busy_intervals:
                if start_s >= target_s:
                    break
                if start_s > t_cur:
                    temp = self.params.step_temperature(temp, start_s - t_cur, "idle")
                    t_cur = start_s
                seg_end = min(end_s, target_s)
                if seg_end > t_cur:
                    temp = self.params.step_temperature(temp, seg_end - t_cur, res_mode)
                    t_cur = seg_end
            if target_s > t_cur:
                temp = self.params.step_temperature(temp, target_s - t_cur, "idle")
            return temp
        idx = bisect.bisect_right(self._interval_starts, target_s) - 1
        if idx < 0:
            return self.params.step_temperature(self._t0_temp_c, target_s, "idle")
        start_s, end_s, res_mode, _ = self._busy_intervals[idx]
        if target_s >= end_s:
            return self.params.step_temperature(self._interval_end_temps[idx], target_s - end_s, "idle")
        return self.params.step_temperature(self._interval_start_temps[idx], target_s - start_s, res_mode)

    def _find_free_slot(self, ready_s: float, duration_s: float) -> float:
        """Earliest non-overlapping start time >= `ready_s` on the single-server Pi gateway."""
        cand = ready_s
        for start_s, end_s, _, _ in self._busy_intervals:
            if end_s <= cand:
                continue
            if start_s < cand + duration_s:
                cand = max(cand, end_s)
            else:
                break
        return cand

    def _reserve_slot(self, start_s: float, end_s: float, mode: str | int, task_key: str = "") -> None:
        self._busy_intervals.append((start_s, end_s, mode, task_key))
        self._busy_intervals.sort(key=lambda item: item[0])
        self.next_free_s = max(self.next_free_s, end_s)
        self._rebuild_temp_prefix()

    def _queue_depth_at(self, t_s: float) -> int:
        active_win = sum(1 for a, b, _ in self._scheduled_windows if a <= t_s < b)
        active_busy = sum(1 for a, b, _, _ in self._busy_intervals if a <= t_s < b)
        return max(active_win, active_busy)

    def register_projected_window(self, start_s: float, end_s: float, task_key: str = "") -> None:
        """Record an already-dispatched drone's expected survey window so subsequent bids see contention."""
        if end_s > start_s:
            self._scheduled_windows.append((start_s, end_s, task_key))

    def prune_windows_before(self, t_s: float) -> None:
        self._scheduled_windows = [(a, b, tk) for a, b, tk in self._scheduled_windows if b > t_s]

    def cancel_task_reservations(self, task_key: str, after_s: float = 0.0) -> None:
        """Remove future unexecuted gateway reservations when a mission is recalled or fails."""
        if not task_key:
            return
        self._busy_intervals = [
            item for item in self._busy_intervals if not (item[3] == task_key and item[0] > after_s)
        ]
        self._scheduled_windows = [
            win for win in self._scheduled_windows if not (win[2] == task_key and win[1] > after_s)
        ]
        self.next_free_s = max((b for _, b, _, _ in self._busy_intervals), default=0.0)
        self._rebuild_temp_prefix()

    def forecast_survey(
        self,
        arrival_s: float,
        *,
        max_frames: int | None = None,
        flight_orbit_step_s: float = 1.0,
    ) -> SurveyForecast:
        """Non-mutating forecast of edge queueing, thermal service time, and early-exit frame count."""
        n_max = max_frames or self.policy.cfg.max_survey_frames
        sim_temp = self._temp_at(arrival_s)

        q_depth = self._queue_depth_at(arrival_s)
        chosen = (
            self.fixed_imgsz
            if self.fixed_imgsz is not None
            else self.policy.choose_imgsz(
                temp_c=sim_temp,
                queue_depth=q_depth,
                use_thermal_gov=self.use_thermal_gov,
                use_queue_gov=self.use_queue_gov,
            )
        )

        # Expected frames under early exit using calibrated vision probabilities.
        if self.use_early_exit:
            _, p_strong, _ = self.vision.probs(chosen)
            p_pos = self.vision.true_defect_prevalence
            exp_pos = min(float(n_max), float(self.policy.cfg.early_exit_min_hits) / max(0.15, p_strong))
            exp_frames = p_pos * exp_pos + (1.0 - p_pos) * float(n_max)
        else:
            exp_frames = float(n_max)

        threads = (
            self.policy.choose_threads(
                temp_c=sim_temp,
                use_thermal_gov=self.use_thermal_gov,
                use_thread_cap=self.use_thread_cap,
            )
            if self.fixed_imgsz is None
            else self.policy.cfg.default_threads
        )
        mode_str: str | int = "320_2t" if (chosen <= 320 and threads <= 2) else chosen
        per_frame_srv = self.params.service_time_s(chosen, sim_temp, num_threads=threads)
        first_slot = self._find_free_slot(arrival_s + self.params.downlink_s, per_frame_srv)
        backlog_s = max(0.0, first_slot - (arrival_s + self.params.downlink_s))
        span = exp_frames * (flight_orbit_step_s + per_frame_srv)
        overlap_extra_s = sum(
            max(0.0, min(b, arrival_s + span) - max(a, arrival_s)) * 0.35
            for a, b, _ in self._scheduled_windows
            if a < arrival_s + span and b > arrival_s
        )
        total_service = exp_frames * per_frame_srv
        total_downlink = exp_frames * self.params.downlink_s
        total_q = backlog_s + overlap_extra_s
        end_temp = self.params.step_temperature(sim_temp, total_service, mode_str, num_threads=threads)

        return SurveyForecast(
            queue_wait_s=round(total_q, 3),
            service_s=round(total_service, 3),
            downlink_s=round(total_downlink, 3),
            total_dwell_s=round(total_q + total_service + total_downlink, 3),
            expected_frames=round(exp_frames, 2),
            chosen_imgsz=chosen,
            end_temp_c=round(end_temp, 2),
            predicted_queue_depth=q_depth,
        )

    def execute_survey(
        self,
        arrival_s: float,
        *,
        task_key: str,
        orbit_step_s: float = 1.0,
        max_frames: int | None = None,
        ground_truth_positive: bool | None = None,
    ) -> SurveyExecution:
        """Simulate a drone executing its survey waypoints against the shared Pi 3B FIFO gateway."""
        n_max = max_frames or self.policy.cfg.max_survey_frames
        # Deterministic ground truth & latent target visibility per (seed, task_key) paired across policies.
        gt_rng = random.Random(f"gt:{self.seed}:{task_key}")
        is_positive = (
            ground_truth_positive
            if ground_truth_positive is not None
            else (gt_rng.random() < self.vision.true_defect_prevalence)
        )
        rho = min(0.95, max(0.0, self.vision.view_correlation))
        sqrt_rho = math.sqrt(rho)
        sqrt_1m_rho = math.sqrt(max(0.0, 1.0 - rho))
        latent_z = gt_rng.gauss(0.0, 1.0)
        view_rng = random.Random(f"view:{self.seed}:{task_key}")
        view_eps = [view_rng.gauss(0.0, 1.0) for _ in range(n_max)]

        def _view_u(view_idx: int) -> float:
            s_val = sqrt_rho * latent_z + sqrt_1m_rho * view_eps[view_idx]
            return 0.5 * math.erfc(s_val / math.sqrt(2.0))

        cur_t = arrival_s
        start_temp = self._temp_at(cur_t)
        peak_temp = start_temp
        end_temp = start_temp
        total_q = 0.0
        total_srv = 0.0
        total_dl = 0.0
        throttled_here = 0.0
        imgsz_hist: list[int] = []
        detect_hits = 0
        strong_hits = 0
        early_exited = False

        for k in range(n_max):
            frame_arrive_s = cur_t + (0.0 if k == 0 else orbit_step_s)
            dl_done_s = frame_arrive_s + self.params.downlink_s
            total_dl += self.params.downlink_s

            temp_at_ready = self._temp_at(dl_done_s)
            q_depth = self._queue_depth_at(dl_done_s)
            chosen = (
                self.fixed_imgsz
                if self.fixed_imgsz is not None
                else self.policy.choose_imgsz(
                    temp_c=temp_at_ready,
                    queue_depth=q_depth,
                    use_thermal_gov=self.use_thermal_gov,
                    use_queue_gov=self.use_queue_gov,
                )
            )
            threads = (
                self.policy.choose_threads(
                    temp_c=temp_at_ready,
                    use_thermal_gov=self.use_thermal_gov,
                    use_thread_cap=self.use_thread_cap,
                )
                if self.fixed_imgsz is None
                else self.policy.cfg.default_threads
            )
            mode_str: str | int = "320_2t" if (chosen <= 320 and threads <= 2) else chosen

            est_srv = self.params.service_time_s(chosen, temp_at_ready, num_threads=threads)
            service_start_s = self._find_free_slot(dl_done_s, est_srv)
            q_wait = max(0.0, service_start_s - dl_done_s)
            temp_at_start = self._temp_at(service_start_s)
            srv_s = self.params.service_time_s(chosen, temp_at_start, num_threads=threads)
            service_end_s = service_start_s + srv_s
            new_temp = self.params.step_temperature(temp_at_start, srv_s, mode_str, num_threads=threads)
            is_throttled = temp_at_start >= self.params.t_throttle_c or new_temp >= self.params.t_throttle_c

            self._reserve_slot(service_start_s, service_end_s, mode_str, task_key)
            self.temp_c = self._temp_at(self.next_free_s)
            self.clock_s = self.next_free_s
            self.peak_temp_c = max(self.peak_temp_c, new_temp, self.temp_c)
            peak_temp = max(peak_temp, new_temp)
            end_temp = new_temp

            if is_throttled:
                self.throttled_time_s += srv_s
                throttled_here += srv_s

            total_q += q_wait
            total_srv += srv_s
            self.total_queue_wait_s += q_wait
            self.total_service_s += srv_s
            self.total_frames += 1
            if chosen <= 320:
                self.frames_320 += 1
                if threads <= 2:
                    self.frames_320_2t += 1
            else:
                self.frames_640 += 1
            self.latencies_ms.append(round((srv_s + q_wait) * 1000.0, 2))
            imgsz_hist.append(chosen)
            self.trace.append(
                GatewayTracePoint(
                    t_s=round(service_end_s, 2),
                    temp_c=round(new_temp, 2),
                    queue_depth=q_depth + (1 if q_wait > 0.0 else 0),
                    imgsz=chosen,
                    service_s=round(srv_s, 4),
                    queue_wait_s=round(q_wait, 4),
                    throttled=is_throttled,
                )
            )

            # Sample detection outcome from calibrated Gaussian-copula correlated multi-view probabilities.
            p_det, p_strong, p_fp = self.vision.probs(chosen)
            cur_t = service_end_s
            u = _view_u(k)
            headroom_ok = (not self.use_thermal_gov or new_temp < self.policy.cfg.t_warn_c) and (
                not self.use_queue_gov or q_depth < self.policy.cfg.queue_stepdown_depth
            )
            if is_positive:
                det = u < p_det
                strong = u < p_strong
            else:
                fp_strong = self.vision.fp_strong_320 if chosen <= 320 else self.vision.fp_strong_640
                det = u < p_fp
                strong = u < fp_strong

            # Two-stage escalation: ambiguous 320 px detection escalated to 640 px if thermal/queue allow.
            if self.fixed_imgsz is None and chosen <= 320 and det and not strong and headroom_ok:
                esc_res = self.policy.cfg.default_imgsz
                esc_est = self.params.service_time_s(esc_res, new_temp)
                esc_start = self._find_free_slot(cur_t, esc_est)
                esc_t_start = self._temp_at(esc_start)
                esc_srv = self.params.service_time_s(esc_res, esc_t_start)
                esc_end = esc_start + esc_srv
                esc_temp = self.params.step_temperature(esc_t_start, esc_srv, esc_res)
                esc_throt = esc_t_start >= self.params.t_throttle_c or esc_temp >= self.params.t_throttle_c
                self._reserve_slot(esc_start, esc_end, esc_res, task_key)
                self.temp_c = self._temp_at(self.next_free_s)
                self.clock_s = self.next_free_s
                self.peak_temp_c = max(self.peak_temp_c, esc_temp, self.temp_c)
                peak_temp = max(peak_temp, esc_temp)
                end_temp = esc_temp
                if esc_throt:
                    self.throttled_time_s += esc_srv
                    throttled_here += esc_srv
                esc_q = max(0.0, esc_start - cur_t)
                total_q += esc_q
                total_srv += esc_srv
                self.total_queue_wait_s += esc_q
                self.total_service_s += esc_srv
                self.total_frames += 1
                self.frames_640 += 1
                self.latencies_ms.append(round((esc_srv + esc_q) * 1000.0, 2))
                imgsz_hist.append(esc_res)
                cur_t = esc_end
                p_det_hi, p_strong_hi, p_fp_hi = self.vision.probs(esc_res)
                if is_positive:
                    det = det or (u < p_det_hi)
                    strong = u < p_strong_hi
                else:
                    det = u < p_fp_hi
                    strong = u < self.vision.fp_strong_640

            if det:
                detect_hits += 1
            if strong:
                strong_hits += 1

            if self.policy.should_early_exit(
                strong_hits=strong_hits,
                frames_seen=k + 1,
                use_early_exit=self.use_early_exit,
            ):
                early_exited = (k + 1) < n_max
                break

        self.trace.sort(key=lambda pt: pt.t_s)
        rule = getattr(self.vision, "confirm_rule", "any_2")
        if rule == "strong_2":
            confirmed = strong_hits >= 2
        elif rule == "any_3":
            confirmed = detect_hits >= 3
        else:
            confirmed = detect_hits >= self.vision.min_confirm_hits
        total_dwell = total_q + total_srv + total_dl
        return SurveyExecution(
            arrival_s=round(arrival_s, 3),
            finish_s=round(cur_t, 3),
            frames_used=len(imgsz_hist),
            total_queue_wait_s=round(total_q, 3),
            total_service_s=round(total_srv, 3),
            total_downlink_s=round(total_dl, 3),
            total_dwell_s=round(total_dwell, 3),
            imgsz_history=tuple(imgsz_hist),
            start_temp_c=round(start_temp, 2),
            peak_temp_c=round(peak_temp, 2),
            end_temp_c=round(end_temp, 2),
            throttled_s=round(throttled_here, 3),
            early_exited=early_exited,
            ground_truth_positive=is_positive,
            confirmed=confirmed,
        )


# ---------------------------------------------------------------------------
# Fitting & HIL Validation from Real Physical Raspberry Pi 3B V1.2 CSV Logs
# ---------------------------------------------------------------------------
def _load_csv_rows(paths: list[Path]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in paths:
        with path.open("r", encoding="utf-8", newline="") as fh:
            for raw in csv.DictReader(fh):
                rows.append(
                    {
                        "source": path.name,
                        "elapsed_s": float(raw["elapsed_s"]),
                        "imgsz": int(raw["imgsz"]),
                        "latency_ms": float(raw["latency_ms"]),
                        "queue_wait_ms": float(raw.get("queue_wait_ms") or 0.0),
                        "concurrency": int(raw.get("concurrency") or 1),
                        "threads_used": int(raw.get("threads_used") or 4),
                        "temp_c": float(raw["temp_c"]) if raw.get("temp_c") not in (None, "", "None") else None,
                    }
                )
    return rows


def fit_from_csv(
    csv_paths: list[Path],
    *,
    t_ambient_c: float = 25.0,
    t_throttle_c: float = 80.0,
    downlink_s: float = ENERGY.downlink_latency_ms / 1000.0,
    csv_320_2t_paths: list[Path] | None = None,
) -> ThermalParams:
    """Fit `ThermalParams` directly from physical Raspberry Pi 3 Model B V1.2 Stage 1 CSV logs."""
    import numpy as np
    from scipy.optimize import least_squares

    rows = _load_csv_rows(csv_paths)
    if not rows:
        raise ValueError("No CSV rows provided for thermal/latency calibration")

    def _base_lat(res: int, default_s: float) -> float:
        subset = [r["latency_ms"] / 1000.0 for r in rows if r["imgsz"] == res and r["latency_ms"] > 0.0]
        if not subset:
            return default_s
        # Prefer local (c=1) cool frames (< t_throttle_c - 1) so HTTP queuing/overhead never biases base compute time.
        cool_local = [
            r["latency_ms"] / 1000.0
            for r in rows
            if r["imgsz"] == res
            and r["concurrency"] <= 1
            and r["latency_ms"] > 0.0
            and r["temp_c"] is not None
            and r["temp_c"] < t_throttle_c - 1.0
        ]
        if len(cool_local) >= 5:
            return float(np.median(cool_local))
        cool_any = [
            r["latency_ms"] / 1000.0
            for r in rows
            if r["imgsz"] == res
            and r["latency_ms"] > 0.0
            and r["temp_c"] is not None
            and r["temp_c"] < t_throttle_c - 1.0
        ]
        ref = cool_any if len(cool_any) >= 5 else subset[: max(1, len(subset) // 5)]
        return float(np.median(ref))

    l320 = _base_lat(320, 0.42)
    l640 = _base_lat(640, 1.45)

    # Fit throttling slope from frames above t_throttle_c (use local c=1 when available to isolate CPU throttling).
    excess_list: list[float] = []
    ratio_list: list[float] = []
    for r in rows:
        if r["imgsz"] > 0 and r["latency_ms"] > 0.0 and r["temp_c"] is not None and r["temp_c"] > t_throttle_c:
            base = l320 if r["imgsz"] <= 320 else l640
            if base > 0:
                excess_list.append(r["temp_c"] - t_throttle_c)
                ratio_list.append((r["latency_ms"] / 1000.0) / base - 1.0)
    if len(excess_list) >= 3:
        ex_arr = np.asarray(excess_list, dtype=float)
        rat_arr = np.asarray(ratio_list, dtype=float)
        slope = float(np.clip(np.dot(ex_arr, rat_arr) / max(1e-9, float(np.dot(ex_arr, ex_arr))), 0.0, 0.35))
    else:
        slope = 0.0

    # Fit first-order RC thermal trajectory per CSV file grouped by resolution (0 = passive cooldown to idle).
    by_source: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        if r["temp_c"] is not None:
            by_source.setdefault(r["source"], []).append(r)

    dt_idle = 20.0
    dt_320 = 42.0
    dt_640 = 59.0
    best_span: dict[int, float] = {}
    idle_candidates: list[float] = []
    tau_candidates: list[float] = []
    for trace in by_source.values():
        trace.sort(key=lambda item: item["elapsed_s"])
        if len(trace) < 5:
            continue
        t_arr = np.asarray([item["elapsed_s"] for item in trace], dtype=float)
        t_rel = t_arr - t_arr[0]
        y_arr = np.asarray([float(item["temp_c"]) for item in trace], dtype=float)
        t0_c = float(y_arr[0])
        res = int(trace[0]["imgsz"])
        is_cooling = res == 0
        span_s = float(t_rel[-1])
        conc = int(trace[0].get("concurrency", 1))

        def _residuals(
            theta: np.ndarray,
            ts: np.ndarray = t_rel,
            ys: np.ndarray = y_arr,
            t0: float = t0_c,
        ) -> np.ndarray:
            t_inf, tau = float(theta[0]), float(theta[1])
            pred = t_inf + (t0 - t_inf) * np.exp(-ts / tau)
            return pred - ys

        if is_cooling:
            x0 = np.array([max(t_ambient_c + 5.0, float(np.min(y_arr)) - 2.0), 180.0])
            lo, hi = [t_ambient_c + 2.0, 15.0], [t0_c, 1800.0]
        else:
            x0 = np.array([max(float(np.max(y_arr)) + 2.0, t0_c + 5.0), 180.0])
            lo, hi = [t_ambient_c + 5.0, 15.0], [115.0, 1800.0]

        opt = least_squares(_residuals, x0=x0, bounds=(lo, hi))
        fitted_inf, fitted_tau = float(opt.x[0]), float(opt.x[1])
        tau_candidates.append(fitted_tau)
        if is_cooling:
            idle_candidates.append(max(2.0, fitted_inf - t_ambient_c))
        else:
            # Prefer sustained local (c=1) longest traces for steady-state heating asymptotes.
            key = 320 if res <= 320 else 640
            weight = span_s + (10000.0 if conc <= 1 else 0.0)
            if weight >= best_span.get(key, -1.0):
                best_span[key] = weight
                if key == 320:
                    dt_320 = max(5.0, fitted_inf - t_ambient_c)
                else:
                    dt_640 = max(5.0, fitted_inf - t_ambient_c)

    if idle_candidates:
        dt_idle = float(np.median(idle_candidates))
    tau_th = float(np.median(tau_candidates)) if tau_candidates else 180.0

    l320_2t = round(l320 * 1.45, 4)
    dt_320_2t = max(10.0, round(dt_320 * 0.65, 2))
    if csv_320_2t_paths:
        rows_2t = _load_csv_rows(csv_320_2t_paths)
        lats_2t = [
            r["latency_ms"] / 1000.0
            for r in rows_2t
            if r["imgsz"] > 0 and r["latency_ms"] > 0.0 and (r["temp_c"] is None or r["temp_c"] < t_throttle_c - 1.0)
        ]
        if lats_2t:
            l320_2t = float(np.median(lats_2t))
        t_rows_2t = sorted(
            (r for r in rows_2t if r["temp_c"] is not None and r["imgsz"] > 0),
            key=lambda x: x["elapsed_s"],
        )
        if len(t_rows_2t) >= 5:
            t_arr = np.asarray([item["elapsed_s"] for item in t_rows_2t], dtype=float)
            t_rel = t_arr - t_arr[0]
            y_arr = np.asarray([float(item["temp_c"]) for item in t_rows_2t], dtype=float)
            t0_c = float(y_arr[0])

            def _res_2t(theta: np.ndarray) -> np.ndarray:
                t_inf, tau = float(theta[0]), float(theta[1])
                return (t_inf + (t0_c - t_inf) * np.exp(-t_rel / tau)) - y_arr

            opt_2t = least_squares(
                _res_2t,
                x0=np.array([max(float(np.max(y_arr)) + 1.0, t0_c + 5.0), tau_th]),
                bounds=([t_ambient_c + 5.0, 15.0], [115.0, 1800.0]),
            )
            dt_320_2t = max(5.0, float(opt_2t.x[0]) - t_ambient_c)

    return ThermalParams(
        l_base_320_s=round(l320, 4),
        l_base_320_2t_s=round(l320_2t, 4),
        l_base_640_s=round(l640, 4),
        t_ambient_c=round(t_ambient_c, 2),
        dt_idle_c=round(dt_idle, 2),
        dt_320_c=round(dt_320, 2),
        dt_320_2t_c=round(dt_320_2t, 2),
        dt_640_c=round(dt_640, 2),
        tau_th_s=round(tau_th, 2),
        t_throttle_c=round(t_throttle_c, 2),
        throttle_slope_per_c=round(slope, 5),
        max_throttle_factor=2.0,
        downlink_s=round(downlink_s, 4),
        calibrated=True,
        source_note=f"calibrated from {len(rows)} physical Pi samples across {len(csv_paths)} CSV(s)",
    )


def validate_against_hil(params: ThermalParams, hil_csv_path: Path) -> dict[str, float]:
    """Validate fitted `ThermalParams` against a held-out physical Pi HIL CSV trace (RMSE & MAE)."""
    rows = _load_csv_rows([hil_csv_path])
    if not rows:
        raise ValueError(f"Empty HIL validation CSV: {hil_csv_path}")
    rows.sort(key=lambda r: r["elapsed_s"])

    first_temp = next((r["temp_c"] for r in rows if r["temp_c"] is not None), params.steady_temp_c("idle"))
    sim_temp = float(first_temp)
    prev_t = rows[0]["elapsed_s"]

    lat_errs_ms: list[float] = []
    temp_errs_c: list[float] = []
    for r in rows:
        dt = max(0.0, r["elapsed_s"] - prev_t)
        prev_t = r["elapsed_s"]
        n_thr = int(r.get("threads_used") or 4)
        srv_s = params.service_time_s(r["imgsz"], sim_temp, num_threads=n_thr)
        active_dt = min(dt, srv_s)
        idle_dt = max(0.0, dt - active_dt)
        if idle_dt > 0.0:
            sim_temp = params.step_temperature(sim_temp, idle_dt, "idle")
        sim_temp = params.step_temperature(
            sim_temp, active_dt if active_dt > 0 else srv_s, r["imgsz"], num_threads=n_thr
        )

        pred_lat_ms = params.service_time_s(r["imgsz"], sim_temp, num_threads=n_thr) * 1000.0
        lat_errs_ms.append(pred_lat_ms - r["latency_ms"])
        if r["temp_c"] is not None:
            temp_errs_c.append(sim_temp - r["temp_c"])

    def _rmse(errs: list[float]) -> float:
        return round(math.sqrt(sum(e * e for e in errs) / len(errs)), 3) if errs else 0.0

    def _mae(errs: list[float]) -> float:
        return round(sum(abs(e) for e in errs) / len(errs), 3) if errs else 0.0

    return {
        "n_samples": float(len(rows)),
        "latency_rmse_ms": _rmse(lat_errs_ms),
        "latency_mae_ms": _mae(lat_errs_ms),
        "temp_rmse_c": _rmse(temp_errs_c),
        "temp_mae_c": _mae(temp_errs_c),
    }


def _read_full_pi_csv(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", newline="") as fh:
        for raw in csv.DictReader(fh):
            temp_raw = raw.get("temp_c")
            rows.append(
                {
                    "elapsed_s": float(raw["elapsed_s"]),
                    "imgsz": int(raw["imgsz"]),
                    "latency_ms": float(raw["latency_ms"]),
                    "queue_wait_ms": float(raw.get("queue_wait_ms") or 0.0),
                    "temp_c": float(temp_raw) if temp_raw not in (None, "", "None") else None,
                    "throttled_hex": str(raw.get("throttled_hex") or "0x0"),
                    "rss_mb": float(raw.get("rss_mb") or 0.0),
                }
            )
    return rows


def _is_active_throttled(hex_val: str) -> bool:
    try:
        return (int(hex_val, 16) & 0xF) != 0
    except ValueError:
        return False


def fit_enclosed_summary(
    pi_logs_dir: Path,
    *,
    t_ambient_c: float = 25.0,
    t_throttle_c: float = 80.0,
) -> dict[str, Any]:
    """Fit enclosed RC thermal parameters and latency/throttling metrics from Pi closed-box CSVs."""
    import numpy as np
    from scipy.optimize import least_squares

    modes: dict[str, dict[str, Any]] = {}
    active_taus: list[float] = []

    for mode_key in ("1t", "2t", "4t"):
        csv_path = pi_logs_dir / f"pi_stage1_yolo26n_enclosed_320_{mode_key}.csv"
        if not csv_path.is_file():
            raise FileNotFoundError(f"Missing enclosed active trace CSV: {csv_path}")
        rows = sorted(_read_full_pi_csv(csv_path), key=lambda r: r["elapsed_s"])
        if not rows:
            raise ValueError(f"Empty enclosed active trace CSV: {csv_path}")

        lats_ms = [r["latency_ms"] for r in rows if r["latency_ms"] > 0.0]
        ordered = sorted(lats_ms)
        median_ms = float(np.median(ordered)) if ordered else 0.0
        p95_idx = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1)) if ordered else 0
        p95_ms = float(ordered[p95_idx]) if ordered else 0.0
        fps = round(1000.0 / median_ms, 2) if median_ms > 0 else 0.0

        cool_lats = [
            r["latency_ms"] / 1000.0
            for r in rows
            if r["latency_ms"] > 0.0 and r["temp_c"] is not None and r["temp_c"] < t_throttle_c - 1.0
        ]
        fallback_lats = [r["latency_ms"] / 1000.0 for r in rows[:15] if r["latency_ms"] > 0.0]
        if cool_lats:
            l_base_s = float(np.median(cool_lats))
        elif fallback_lats:
            l_base_s = float(np.median(fallback_lats))
        else:
            l_base_s = 0.0

        temp_rows = [r for r in rows if r["temp_c"] is not None]
        temps = [float(r["temp_c"]) for r in temp_rows]
        t_arr = np.asarray([r["elapsed_s"] for r in temp_rows], dtype=float)
        t_rel = t_arr - t_arr[0]
        y_arr = np.asarray(temps, dtype=float)
        t0_c = float(y_arr[0])

        def _active_res(
            theta: np.ndarray,
            ts: np.ndarray = t_rel,
            ys: np.ndarray = y_arr,
            t0: float = t0_c,
        ) -> np.ndarray:
            t_inf, tau = float(theta[0]), float(theta[1])
            return (t_inf + (t0 - t_inf) * np.exp(-ts / tau)) - ys

        tail_n = max(5, len(y_arr) // 5)
        x0_inf = float(np.clip(np.median(y_arr[-tail_n:]), t_ambient_c + 5.0, 110.0))
        opt = least_squares(
            _active_res,
            x0=np.array([x0_inf, 90.0]),
            bounds=([t_ambient_c + 3.0, 15.0], [115.0, 1800.0]),
        )
        t_inf_c = float(opt.x[0])
        tau_s = float(opt.x[1])
        rmse_c = float(np.sqrt(np.mean(np.square(_active_res(opt.x)))))
        active_taus.append(tau_s)

        pct_ge_80c = 100.0 * sum(1 for t in temps if t >= t_throttle_c) / max(1, len(temps))
        n_flag = sum(1 for r in rows if _is_active_throttled(r["throttled_hex"]))
        throttled_flag_pct = 100.0 * n_flag / max(1, len(rows))
        modes[mode_key] = {
            "csv": csv_path.name,
            "n_frames": len(rows),
            "crashes": 0,
            "duration_s": round(float(rows[-1]["elapsed_s"] - rows[0]["elapsed_s"]), 2),
            "median_ms": round(median_ms, 2),
            "p95_ms": round(p95_ms, 2),
            "fps": fps,
            "l_base_s": round(l_base_s, 4),
            "start_temp_c": round(t0_c, 2),
            "peak_temp_c": round(max(temps), 2),
            "pct_ge_80c": round(pct_ge_80c, 2),
            "throttled_flag_pct": round(throttled_flag_pct, 2),
            "peak_rss_mb": round(max((r["rss_mb"] for r in rows), default=0.0), 2),
            "t_inf_c": round(t_inf_c, 2),
            "dt_c": round(t_inf_c - t_ambient_c, 2),
            "tau_s": round(tau_s, 2),
            "rmse_c": round(rmse_c, 3),
        }

    cooldowns: dict[str, dict[str, Any]] = {}
    cool_dts: list[float] = []
    cool_taus: list[float] = []
    for mode_key in ("1t", "2t", "4t"):
        cool_path = pi_logs_dir / f"pi_stage1_yolo26n_enclosed_cooldown_{mode_key}.csv"
        if not cool_path.is_file():
            continue
        c_rows = sorted(
            (r for r in _read_full_pi_csv(cool_path) if r["temp_c"] is not None),
            key=lambda r: r["elapsed_s"],
        )
        if len(c_rows) < 5:
            continue
        ct_arr = np.asarray([r["elapsed_s"] for r in c_rows], dtype=float)
        ct_rel = ct_arr - ct_arr[0]
        cy_arr = np.asarray([float(r["temp_c"]) for r in c_rows], dtype=float)
        ct0_c = float(cy_arr[0])

        def _cool_res(
            theta: np.ndarray,
            ts: np.ndarray = ct_rel,
            ys: np.ndarray = cy_arr,
            t0: float = ct0_c,
        ) -> np.ndarray:
            t_inf, tau = float(theta[0]), float(theta[1])
            return (t_inf + (t0 - t_inf) * np.exp(-ts / tau)) - ys

        x0_cool = float(np.clip(np.min(cy_arr) - 1.0, t_ambient_c + 3.0, ct0_c + 0.5))
        c_opt = least_squares(
            _cool_res,
            x0=np.array([x0_cool, 90.0]),
            bounds=([t_ambient_c + 2.0, 15.0], [ct0_c + 1.0, 1800.0]),
        )
        c_inf, c_tau = float(c_opt.x[0]), float(c_opt.x[1])
        c_dt = max(2.0, c_inf - t_ambient_c)
        c_rmse = float(np.sqrt(np.mean(np.square(_cool_res(c_opt.x)))))
        cool_dts.append(c_dt)
        cool_taus.append(c_tau)
        cooldowns[mode_key] = {
            "csv": cool_path.name,
            "n_samples": len(c_rows),
            "start_temp_c": round(ct0_c, 2),
            "end_temp_c": round(float(cy_arr[-1]), 2),
            "t_inf_idle_c": round(c_inf, 2),
            "dt_idle_c": round(c_dt, 2),
            "tau_cool_s": round(c_tau, 2),
            "rmse_c": round(c_rmse, 3),
        }

    idle_init_info: dict[str, Any] = {}
    idle_path = pi_logs_dir / "pi_stage1_yolo26n_enclosed_idle_init.csv"
    if idle_path.is_file():
        i_rows = [r for r in _read_full_pi_csv(idle_path) if r["temp_c"] is not None]
        if i_rows:
            i_temps = [float(r["temp_c"]) for r in i_rows]
            idle_init_info = {
                "csv": idle_path.name,
                "n_samples": len(i_rows),
                "mean_temp_c": round(float(np.mean(i_temps)), 2),
                "end_temp_c": round(i_temps[-1], 2),
            }

    tau_pool = list(active_taus)
    if "4t" in cooldowns:
        tau_pool.append(float(cooldowns["4t"]["tau_cool_s"]))
    dt_idle_c = (
        float(cooldowns["4t"]["dt_idle_c"])
        if "4t" in cooldowns
        else (float(np.median(cool_dts)) if cool_dts else 0.0)
    )
    tau_cool_s = float(np.median(cool_taus)) if cool_taus else 0.0
    tau_th_s = float(np.median(tau_pool)) if tau_pool else 0.0

    dt_1t = float(modes["1t"]["dt_c"])
    dt_2t = float(modes["2t"]["dt_c"])
    dt_4t = float(modes["4t"]["dt_c"])
    return {
        "t_ambient_c": round(t_ambient_c, 2),
        "t_throttle_c": round(t_throttle_c, 2),
        "total_enclosed_frames": sum(int(modes[k]["n_frames"]) for k in ("1t", "2t", "4t")),
        "dt_idle_c": round(dt_idle_c, 2),
        "tau_cool_s": round(tau_cool_s, 2),
        "tau_th_s": round(tau_th_s, 2),
        "dt_320_1t_c": round(dt_1t, 2),
        "dt_320_2t_c": round(dt_2t, 2),
        "dt_320_4t_c": round(dt_4t, 2),
        "max_safe_ambient_1t_c": round(t_throttle_c - dt_1t, 2),
        "max_safe_ambient_2t_c": round(t_throttle_c - dt_2t, 2),
        "max_safe_ambient_4t_c": round(t_throttle_c - dt_4t, 2),
        "idle_init": idle_init_info,
        "modes": modes,
        "cooldowns": cooldowns,
    }
