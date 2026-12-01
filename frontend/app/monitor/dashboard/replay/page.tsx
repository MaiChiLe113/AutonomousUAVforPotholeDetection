import type { Metadata } from "next";

import ResearchReplay from "@/components/monitor/ResearchReplay";

export const metadata: Metadata = { title: "Research Replay | Pothole UAV" };

export default function ReplayPage() {
  return <ResearchReplay />;
}
