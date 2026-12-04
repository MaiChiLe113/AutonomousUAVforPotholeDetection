"""Export the registered FP32 model to an INT8 edge package (SCRUM-35).
python -m run.export_edge --target jetson|pi --weights PATH --version V [--imgsz 640] [--data-yaml PATH]"""

import argparse
from dataclasses import replace
from pathlib import Path

from config import EXPORT
from ml.build import build_data_yaml_from_disk, build_exporter


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--target", required=True, choices=list(EXPORT.formats))
    p.add_argument("--weights", type=Path, required=True)
    p.add_argument("--version", required=True, help="registry model version")
    p.add_argument("--imgsz", type=int, default=EXPORT.imgsz, help="export image size (e.g. 640 or 320)")
    p.add_argument("--data-yaml", type=Path, default=None, help="calibration/validation data.yaml path")
    a = p.parse_args()

    data_yaml = a.data_yaml
    if data_yaml is None:
        try:
            data_yaml = build_data_yaml_from_disk()
        except (NotImplementedError, FileNotFoundError):
            data_yaml = None

    cfg = replace(EXPORT, imgsz=a.imgsz)
    print(build_exporter(a.target, cfg)(a.weights, data_yaml, a.version))


if __name__ == "__main__":
    main()
