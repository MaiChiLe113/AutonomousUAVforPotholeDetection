"""Write or verify the Digital Twin fixture with python -m run.export_dispatch_replay."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from app.services.dispatch_replay import build_dispatch_replay
from config import ROOT

DEFAULT_OUTPUT = ROOT.parent / "frontend" / "public" / "replays" / "district-1-dispatch.json"


def main() -> None:
    parser = argparse.ArgumentParser(description="Export the paired, simulated UAV dispatch replay.")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--check", action="store_true", help="Regenerate in memory and compare with the saved fixture.")
    args = parser.parse_args()
    replay = build_dispatch_replay()
    data = json.dumps(replay, indent=2, allow_nan=False) + "\n"

    if args.check:
        if not args.output.is_file() or args.output.read_text(encoding="utf-8") != data:
            parser.error(f"{args.output} differs from the generated replay")
        print(f"Verified {args.output}")
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="\n", dir=args.output.parent, delete=False
            ) as stream:
                temporary = Path(stream.name)
                stream.write(data)
            temporary.replace(args.output)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        print(f"Wrote {args.output}")

    for run in replay["runs"]:
        metrics = run["metrics"]
        print(
            f"{run['label']}: {metrics['featured_report_wait_s']:.2f} s featured wait, "
            f"{metrics['mean_survey_wait_s']:.2f} s mean wait, {metrics['battery_swaps']} swaps"
        )


if __name__ == "__main__":
    main()
