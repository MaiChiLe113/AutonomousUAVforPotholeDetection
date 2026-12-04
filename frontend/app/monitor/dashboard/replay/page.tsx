import type { Metadata } from "next";

import ResearchReplay from "@/components/monitor/ResearchReplay";
import RoleGate from "@/components/RoleGate";

export const metadata: Metadata = { title: "Research Replay | Pothole UAV" };

export default function ReplayPage() {
  return (
    <RoleGate role="monitor">
      <ResearchReplay />
    </RoleGate>
  );
}
