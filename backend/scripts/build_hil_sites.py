"""Build a balanced 20-site (10 positive + 10 hard-negative) multi-view aerial HIL benchmark set.

Draws exclusively from `data/eval/aerial_test` (zero overlap with `val_sample`) and generates 8
deterministic orbit-perturbed JPEG viewpoints per site for live LAN Raspberry Pi HIL testing.
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any

from PIL import Image, ImageEnhance

from config import ROOT

_ORBIT_TRANSFORMS: tuple[tuple[float, float, float], ...] = (
    (-12.0, 0.94, 0.96),
    (-8.0, 0.97, 1.00),
    (-4.0, 1.00, 1.03),
    (0.0, 1.00, 1.00),
    (4.0, 0.96, 0.98),
    (8.0, 0.98, 1.04),
    (12.0, 0.95, 0.97),
    (15.0, 0.93, 1.02),
)


def _generate_orbit_views(src_img: Path, site_dir: Path) -> list[str]:
    site_dir.mkdir(parents=True, exist_ok=True)
    rel_paths: list[str] = []
    with Image.open(src_img) as raw:
        rgb = raw.convert("RGB")
        w, h = rgb.size
        for k, (angle, crop_frac, bright) in enumerate(_ORBIT_TRANSFORMS):
            img = rgb
            if crop_frac < 1.0:
                cw, ch = max(32, int(round(w * crop_frac))), max(32, int(round(h * crop_frac)))
                dx = (w - cw) // 2
                dy = (h - ch) // 2
                img = img.crop((dx, dy, dx + cw, dy + ch)).resize((w, h), Image.Resampling.BILINEAR)
            if abs(angle) > 1e-3:
                img = img.rotate(angle, resample=Image.Resampling.BILINEAR, expand=False, fillcolor=(114, 114, 114))
            if abs(bright - 1.0) > 1e-3:
                img = ImageEnhance.Brightness(img).enhance(bright)
            out_name = f"view_{k}.jpg"
            img.save(site_dir / out_name, format="JPEG", quality=90)
            rel_paths.append(out_name)
    return rel_paths


def build_hil_sites(
    eval_root: Path = ROOT / "data" / "eval",
    out_dir: Path = ROOT / "runs" / "paper" / "hil_sites_20",
    *,
    n_pos: int = 10,
    n_neg: int = 10,
) -> Path:
    test_imgs_dir = eval_root / "aerial_test" / "images"
    test_lbls_dir = eval_root / "aerial_test" / "labels"
    val_dir = eval_root / "val_sample" / "images"
    val_names = {p.name for p in val_dir.glob("*")} if val_dir.is_dir() else set()

    info_rows: dict[str, dict[str, str]] = {}
    info_csv = eval_root / "test" / "image_info.csv"
    if info_csv.is_file():
        with info_csv.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                info_rows[row["image"]] = row

    rdv_pos: list[Path] = []
    rdd_pos: list[Path] = []
    hard_neg: list[Path] = []
    for img_path in sorted(test_imgs_dir.glob("*")):
        if not img_path.is_file() or img_path.name in val_names:
            continue
        lbl = test_lbls_dir / f"{img_path.stem}.txt"
        has_box = lbl.is_file() and bool(lbl.read_text(encoding="utf-8").strip())
        src = info_rows.get(img_path.name, {}).get("source", "")
        if has_box:
            if src == "rdv":
                rdv_pos.append(img_path)
            elif src == "rdd":
                rdd_pos.append(img_path)
        else:
            if src == "rdd":
                hard_neg.append(img_path)

    # Evenly spaced deterministic selection across RDV + RDD positives and RDD hard negatives.
    def _pick_even(pool: list[Path], k: int) -> list[Path]:
        if k <= 0 or not pool:
            return []
        if len(pool) <= k:
            return pool[:k]
        step = len(pool) / k
        return [pool[int(i * step)] for i in range(k)]

    pos_rdv_k = min(len(rdv_pos), n_pos // 2)
    pos_rdd_k = n_pos - pos_rdv_k
    chosen_pos = _pick_even(rdv_pos, pos_rdv_k) + _pick_even(rdd_pos, pos_rdd_k)
    chosen_neg = _pick_even(hard_neg, n_neg)

    # Interleave positive and negative sites so concurrent bursts see realistic mixed traffic.
    paired: list[tuple[Path, bool]] = []
    for idx in range(max(len(chosen_pos), len(chosen_neg))):
        if idx < len(chosen_pos):
            paired.append((chosen_pos[idx], True))
        if idx < len(chosen_neg):
            paired.append((chosen_neg[idx], False))

    out_dir.mkdir(parents=True, exist_ok=True)
    sites_meta: list[dict[str, Any]] = []
    for idx, (src_path, is_pos) in enumerate(paired):
        tag = "pos" if is_pos else "neg"
        sdir = out_dir / f"site_{idx:02d}_{tag}"
        views = _generate_orbit_views(src_path, sdir)
        sites_meta.append(
            {
                "site_idx": idx,
                "site_id": sdir.name,
                "source_image": src_path.name,
                "source_dataset": info_rows.get(src_path.name, {}).get("source", "unknown"),
                "is_positive": is_pos,
                "views": views,
            }
        )

    manifest_payload = {
        "n_sites": len(sites_meta),
        "n_pos": len(chosen_pos),
        "n_neg": len(chosen_neg),
        "sites": sites_meta,
    }
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest_payload, indent=2), encoding="utf-8")
    return manifest_path


def main() -> None:
    p = argparse.ArgumentParser(description="Generate balanced 20-site multi-view aerial HIL benchmark.")
    p.add_argument("--eval-root", type=Path, default=ROOT / "data" / "eval")
    p.add_argument("--out-dir", type=Path, default=ROOT / "runs" / "paper" / "hil_sites_20")
    p.add_argument("--n-pos", type=int, default=10)
    p.add_argument("--n-neg", type=int, default=10)
    a = p.parse_args()
    manifest = build_hil_sites(a.eval_root, a.out_dir, n_pos=a.n_pos, n_neg=a.n_neg)
    print(f"Built HIL sites manifest -> {manifest}")


if __name__ == "__main__":
    main()
