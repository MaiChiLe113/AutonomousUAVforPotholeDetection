import { REPLAY } from "./config";
import type { LatLng } from "./map";

interface ReplayPose {
  lat: number;
  lon: number;
  altitude_m: number;
  battery_pct: number;
}

export type ReplayPhase = keyof typeof REPLAY.phaseLabels;

interface ReplaySegment {
  mission_id: number;
  phase: Exclude<ReplayPhase, "idle">;
  start_s: number;
  end_s: number;
  start: ReplayPose;
  end: ReplayPose;
  heading_deg: number;
}

export interface ReplayReport {
  report_id: number;
  arrival_s: number;
  lat: number;
  lon: number;
}

export interface ReplayMission {
  mission_id: number;
  report_id: number;
  drone_id: string;
  launch_mode: "base" | "chained" | "diversion";
  dispatch_s: number;
  survey_start_s: number;
  survey_complete_s: number;
  landed_s: number | null;
  projected_landing_battery_pct: number;
}

export interface ReplayRun {
  policy_id: string;
  label: string;
  metrics: {
    reports_served: number;
    featured_report_wait_s: number;
    mean_survey_wait_s: number;
    battery_swaps: number;
  };
  missions: ReplayMission[];
  tracks: Record<string, ReplaySegment[]>;
}

export interface DispatchReplay {
  schema_version: number;
  scenario_id: string;
  district: string;
  base: ReplayPose;
  service_radius_m: number;
  return_reserve_pct: number;
  featured_report_id: number;
  reports: ReplayReport[];
  duration_s: number;
  runs: ReplayRun[];
}

export interface ReplayDroneFrame {
  id: string;
  position: LatLng;
  headingDeg: number;
  phase: ReplayPhase;
  batteryPct: number;
  trail: LatLng[];
  color: string;
}

export async function loadDispatchReplay(): Promise<DispatchReplay> {
  const response = await fetch(REPLAY.fixtureUrl);
  if (!response.ok) throw new Error(`Replay data could not be loaded (${response.status}).`);

  const replay: DispatchReplay = await response.json();
  if (
    replay?.schema_version !== 1 ||
    !Number.isFinite(replay.duration_s) ||
    replay.duration_s <= 0 ||
    !Array.isArray(replay.runs) ||
    replay.runs.length !== 2 ||
    !Array.isArray(replay.reports) ||
    !replay.reports.some((report) => report.report_id === replay.featured_report_id) ||
    !replay.runs.every((run) => run.missions?.some((mission) => (
      mission.report_id === replay.featured_report_id && run.tracks?.[mission.drone_id]?.length > 0
    )))
  ) {
    throw new Error("The replay data has an unsupported format.");
  }
  return replay;
}

export const replayPoint = ({ lat, lon }: { lat: number; lon: number }): LatLng => [lat, lon];

const interpolate = (start: number, end: number, fraction: number) => start + (end - start) * fraction;

export function replayDroneFrames(run: ReplayRun, base: ReplayPose, time: number): ReplayDroneFrame[] {
  return Object.entries(run.tracks).map(([id, track], index) => {
    const upcoming = track.findIndex((segment) => time < segment.end_s);
    const next = track[upcoming];
    const active = next && time >= next.start_s ? next : undefined;
    const past = track.slice(0, upcoming === -1 ? track.length : upcoming);
    const previous = past.at(-1);
    const fraction = active ? (time - active.start_s) / (active.end_s - active.start_s) : 0;
    const held = previous?.end ?? base;
    const position: LatLng = active
      ? [interpolate(active.start.lat, active.end.lat, fraction), interpolate(active.start.lon, active.end.lon, fraction)]
      : replayPoint(held);
    // Swaps hold the old battery value until the swap interval finishes.
    const batteryPct = active
      ? interpolate(active.start.battery_pct, active.end.battery_pct, active.phase === "swap" ? 0 : fraction)
      : held.battery_pct;
    const trail = past.length ? [replayPoint(past[0].start), ...past.map((segment) => replayPoint(segment.end))] : [];
    if (active) {
      if (!previous) trail.push(replayPoint(active.start));
      trail.push(position);
    }

    return {
      id,
      position,
      headingDeg: active?.heading_deg ?? previous?.heading_deg ?? 0,
      phase: active?.phase ?? "idle",
      batteryPct,
      trail,
      color: REPLAY.uavColors[index % REPLAY.uavColors.length],
    };
  });
}

export function featuredReplayRoute(run: ReplayRun, mission: ReplayMission): LatLng[] {
  const route = run.tracks[mission.drone_id].filter(
    (segment) => segment.mission_id === mission.mission_id && segment.start_s < mission.survey_complete_s,
  );
  return route.length ? [replayPoint(route[0].start), ...route.map(({ end }) => replayPoint(end))] : [];
}

export function replayReportStatus(report: ReplayReport, mission: ReplayMission, time: number): string {
  if (time < report.arrival_s) return "Pending release";
  if (time < mission.dispatch_s) return "Queued";
  if (time < mission.survey_start_s) {
    if (mission.launch_mode === "diversion") return "Diverted mid-return";
    if (mission.launch_mode === "chained") return "Chained after survey";
    return "Dispatched from base";
  }
  if (time < mission.survey_complete_s) return "Surveying";
  return "Survey complete";
}

export function formatReplayTime(seconds: number): string {
  const total = Math.floor(seconds);
  return `${Math.floor(total / 60)}:${(total % 60).toString().padStart(2, "0")}`;
}
