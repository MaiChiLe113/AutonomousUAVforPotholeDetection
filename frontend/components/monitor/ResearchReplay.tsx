"use client";

import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";

import MapView, { type MapMarker } from "@/components/MapView";
import { Banner, Button, ButtonLink, Icon, LoadingState, SegmentedControl } from "@/components/ui";
import { cn } from "@/lib/cn";
import { MONITOR_ROUTES, REPLAY } from "@/lib/config";
import {
  featuredReplayRoute,
  formatReplayTime,
  loadDispatchReplay,
  replayDroneFrames,
  replayPoint,
  replayReportStatus,
  type DispatchReplay,
  type ReplayMission,
  type ReplayReport,
  type ReplayRun,
} from "@/lib/dispatchReplay";
import { usePoll } from "@/lib/hooks";

const CARD = "min-w-0 overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm";

export default function ResearchReplay() {
  const { data: replay, error, loading, refresh } = usePoll(loadDispatchReplay, null);

  return (
    <div className="min-h-full bg-slate-50">
      <div className="mx-auto max-w-7xl px-3 py-5 sm:px-6 sm:py-7">
        <header className="mb-5 flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 className="text-2xl font-semibold tracking-tight text-slate-950 sm:text-3xl">Research Replay</h1>
            {replay && <p className="mt-1 text-sm text-slate-600">{replay.district} · Simulated UAV fleet</p>}
          </div>
          <ButtonLink href={MONITOR_ROUTES.dashboard()} variant="secondary" icon={<Icon name="back" size={16} />}>
            Fleet dashboard
          </ButtonLink>
        </header>
        {loading && <LoadingState className="py-16" text="Loading replay…" />}
        {error && (
          <Banner tone="danger">
            <p>{error}</p>
            <Button variant="secondary" size="sm" className="mt-2" onClick={refresh}>Retry</Button>
          </Banner>
        )}
        {replay && <ReplayPlayer key={replay.scenario_id} replay={replay} />}
      </div>
    </div>
  );
}

function ReplayPlayer({ replay }: { replay: DispatchReplay }) {
  const [policy, setPolicy] = useState(replay.runs[0].policy_id);
  const [playing, setPlaying] = useState(false);
  const [time, setTime] = useState(0);
  const cursor = useRef(0);
  const timelineId = useId();
  const duration = replay.duration_s;
  const run = replay.runs.find((item) => item.policy_id === policy) ?? replay.runs[0];
  // The fixture loader requires the featured report and its mission in both runs.
  const featured = replay.reports.find((report) => report.report_id === replay.featured_report_id)!;
  const mission = run.missions.find((item) => item.report_id === featured.report_id)!;
  const frames = useMemo(() => replayDroneFrames(run, replay.base, time), [run, replay.base, time]);
  const featuredUav = frames.find((frame) => frame.id === mission.drone_id);
  const featuredRoute = useMemo(() => featuredReplayRoute(run, mission), [run, mission]);

  const seek = useCallback((seconds: number) => {
    const clamped = Math.max(0, Math.min(duration, seconds));
    cursor.current = clamped;
    setTime(clamped);
  }, [duration]);

  useEffect(() => {
    if (!playing) return;
    let last = performance.now();
    let frameId: number;

    function advance(now: number) {
      const elapsed = now - last;
      if (elapsed >= REPLAY.frameIntervalMs) {
        seek(cursor.current + elapsed * REPLAY.speed / 1000);
        last = now;
        if (cursor.current >= duration) {
          setPlaying(false);
          return;
        }
      }
      frameId = requestAnimationFrame(advance);
    }

    frameId = requestAnimationFrame(advance);
    return () => cancelAnimationFrame(frameId);
  }, [duration, playing, seek]);

  function jump(seconds: number) {
    setPlaying(false);
    seek(seconds);
  }

  function togglePlayback() {
    if (!playing && cursor.current >= duration) seek(0);
    setPlaying(!playing);
  }

  const markers: MapMarker[] = replay.reports
    .filter((report) => report.report_id !== featured.report_id && report.arrival_s <= time)
    .map((report) => ({
      id: report.report_id,
      position: replayPoint(report),
      color: "#64748b",
      label: `Report #${report.report_id}`,
    }));
  markers.push(...frames.filter((frame) => frame !== featuredUav).map((frame) => ({
    id: frame.id,
    position: frame.position,
    color: frame.color,
    label: `${frame.id} · ${REPLAY.phaseLabels[frame.phase]}`,
  })));

  const base = replayPoint(replay.base);
  const status = replayReportStatus(featured, mission, time);
  const currentClock = formatReplayTime(time);
  const endClock = formatReplayTime(duration);
  const showRoute = time >= mission.dispatch_s && time < mission.survey_complete_s;

  return (
    <div className="grid min-w-0 gap-4 lg:grid-cols-[minmax(0,1fr)_21rem] lg:items-start lg:gap-5">
      <section className={CARD} aria-label="Replay map and playback">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 px-3 py-3 sm:px-4">
          <SegmentedControl
            ariaLabel="Playback policy"
            size="sm"
            options={replay.runs.map((item) => ({ value: item.policy_id, label: item.label }))}
            value={run.policy_id}
            onChange={setPolicy}
          />
          <span className="text-xs font-medium text-slate-600">{REPLAY.speed}× playback</span>
        </div>

        <div className="relative h-[clamp(17rem,49vh,34rem)]" aria-label="Simulated fleet map">
          <MapView
            center={base}
            zoom={REPLAY.mapZoom}
            circle={{ center: base, radiusM: replay.service_radius_m }}
            home={base}
            markers={markers}
            pin={time >= featured.arrival_s ? {
              position: replayPoint(featured),
              color: REPLAY.featuredPinColor,
              label: `Report #${featured.report_id} · ${status}`,
            } : null}
            uav={featuredUav && {
              position: featuredUav.position,
              headingDeg: featuredUav.headingDeg,
              label: featuredUav.id,
            }}
            plannedRoute={showRoute ? featuredRoute : undefined}
            trail={featuredUav?.trail}
            fitKey={replay.scenario_id}
            avoidPanel={false}
          />
        </div>

        <div className="space-y-3 border-t border-slate-200 px-3 py-3 sm:px-4 sm:py-4">
          <div className="flex flex-wrap items-center gap-2">
            <Button size="sm" className="min-w-20" onClick={togglePlayback}>{playing ? "Pause" : "Play"}</Button>
            <Button variant="secondary" size="sm" onClick={() => jump(0)} icon={<Icon name="refresh" size={14} />}>
              Restart
            </Button>
            <Button variant="ghost" size="sm" onClick={() => jump(featured.arrival_s)}>
              Jump to report #{featured.report_id}
            </Button>
          </div>
          <div className="flex items-center gap-3">
            <label htmlFor={timelineId} className="sr-only">Replay time</label>
            <input
              id={timelineId}
              type="range"
              min={0}
              max={duration}
              step={REPLAY.timelineStepS}
              value={time}
              aria-valuetext={`${currentClock} of ${endClock}`}
              onChange={(event) => jump(event.currentTarget.valueAsNumber)}
              className="h-6 min-w-0 flex-1 cursor-pointer accent-accent focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
            />
            <span className="shrink-0 text-xs font-medium tabular-nums text-slate-600">{currentClock} / {endClock}</span>
          </div>
        </div>
      </section>

      <aside className="min-w-0 space-y-4">
        <FeaturedReport report={featured} mission={mission} status={status} time={time} reserve={replay.return_reserve_pct} />
        <PolicyComparison runs={replay.runs} selectedPolicy={run.policy_id} featuredId={featured.report_id} />
        <section className={cn(CARD, "p-4")} aria-label="Replay fleet">
          <h2 className="mb-2 text-sm font-semibold text-slate-900">Fleet</h2>
          <ul className="divide-y divide-slate-100">
            {frames.map((frame) => (
              <li key={frame.id} className="flex items-center gap-2 py-1.5 text-xs">
                <span aria-hidden="true" className="size-2 shrink-0 rounded-full" style={{ backgroundColor: frame.color }} />
                <span className="mr-auto font-medium text-slate-800">{frame.id}</span>
                <span className="text-slate-600">{REPLAY.phaseLabels[frame.phase]}</span>
                <span className="w-9 shrink-0 text-right font-semibold tabular-nums text-slate-800">{Math.round(frame.batteryPct)}%</span>
              </li>
            ))}
          </ul>
        </section>
      </aside>
    </div>
  );
}

function FeaturedReport({ report, mission, status, time, reserve }: {
  report: ReplayReport;
  mission: ReplayMission;
  status: string;
  time: number;
  reserve: number;
}) {
  const released = time >= report.arrival_s;
  const dispatched = time >= mission.dispatch_s;
  const reached = time >= mission.survey_start_s;
  const landed = mission.landed_s !== null && time >= mission.landed_s;

  return (
    <section className={cn(CARD, "p-4")} aria-label={`Featured report #${report.report_id}`}>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-sm font-semibold text-slate-900">Report #{report.report_id}</h2>
        <span role="status" className={cn(
          "rounded-full px-2.5 py-1 text-xs font-semibold",
          reached ? "bg-emerald-50 text-emerald-800" : dispatched ? "bg-accent-soft text-accent" : "bg-amber-50 text-amber-900",
        )}>{status}</span>
      </div>
      <dl className="space-y-1.5 text-xs">
        <div className="flex justify-between gap-2">
          <dt className="text-slate-600">{released ? "Released" : "Scheduled release"}</dt>
          <dd className="font-medium tabular-nums text-slate-900">{formatReplayTime(report.arrival_s)}</dd>
        </div>
        <div className="flex justify-between gap-2">
          <dt className="text-slate-600">Assigned UAV</dt>
          <dd className="font-medium text-slate-900">{dispatched ? mission.drone_id : "—"}</dd>
        </div>
        <div className="flex justify-between gap-2">
          <dt className="text-slate-600">Survey started</dt>
          <dd className="font-medium tabular-nums text-slate-900">{reached ? formatReplayTime(mission.survey_start_s) : "—"}</dd>
        </div>
        {landed && (
          <div className="flex justify-between gap-2 border-t border-slate-100 pt-2">
            <dt className="text-slate-600">Landing battery <span className="text-slate-500">({reserve}% reserve)</span></dt>
            <dd className="font-medium tabular-nums text-emerald-800">{mission.projected_landing_battery_pct.toFixed(2)}%</dd>
          </div>
        )}
      </dl>
    </section>
  );
}

function PolicyComparison({ runs, selectedPolicy, featuredId }: {
  runs: ReplayRun[];
  selectedPolicy: string;
  featuredId: number;
}) {
  const rows = [
    { label: `Report #${featuredId} wait`, metric: "featured_report_wait_s", seconds: true },
    { label: "Mean survey wait", metric: "mean_survey_wait_s", seconds: true },
    { label: "Battery swaps", metric: "battery_swaps", seconds: false },
    { label: "Reports served", metric: "reports_served", seconds: false },
  ] as const;

  return (
    <section className={cn(CARD, "p-4")} aria-label="Full replay comparison">
      <h2 className="mb-2.5 text-sm font-semibold text-slate-900">Full replay comparison</h2>
      <table className="w-full border-collapse text-xs tabular-nums">
        <thead>
          <tr className="border-b border-slate-200 text-slate-600">
            <th scope="col" className="pb-2 text-left font-medium">Metric</th>
            {runs.map((item) => (
              <th
                key={item.policy_id}
                scope="col"
                className={cn("w-[30%] px-1 pb-2 text-right font-medium", item.policy_id === selectedPolicy && "text-accent")}
              >
                {item.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-100">
          {rows.map(({ label, metric, seconds }) => (
            <tr key={metric}>
              <th scope="row" className="py-2 text-left font-normal text-slate-700">{label}</th>
              {runs.map((item) => (
                <td
                  key={item.policy_id}
                  className={cn(
                    "whitespace-nowrap px-1 py-2 text-right font-medium text-slate-800",
                    item.policy_id === selectedPolicy && "bg-accent-soft text-accent",
                  )}
                >
                  {seconds ? `${item.metrics[metric].toFixed(2)} s` : item.metrics[metric]}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}
