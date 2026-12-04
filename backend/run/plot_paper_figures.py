"""Generate IEEE-styled 300 DPI PDF/PNG conference figures from `runs/paper/` experiment artifacts."""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.patches as patches
import matplotlib.pyplot as plt
import numpy as np
from PIL import Image
from scipy.stats import t as student_t

from config import DATA, FLEET, INFER
from edge.benchmark import _build_runner
from sim.urban_map import DEFAULT_OSM_CACHE, load_road_nodes

# Colorblind-safe Okabe-Ito palette suitable for IEEE print & PDF.
_COLORS = {
    "FIFO-Idle": "#999999",
    "SSI-Auction": "#E69F00",
    "SSI-Auction+EE": "#CC79A7",
    "SSI-Auction+EE+GW": "#AA4499",
    "Insertion-640": "#D55E00",
    "Insertion-640+EE": "#009E73",
    "Insertion+EE+GW": "#117733",
    "Insertion-320": "#56B4E9",
    "CTA-Dispatch": "#0072B2",
    "SSD+EE+GW": "#0072B2",
    "CTA-NoThermal": "#CC79A7",
    "CTA-NoAdaptiveRes": "#CC79A7",
    "CTA-NoThermalTrig": "#D55E00",
    "CTA-NoQueueTrig": "#56B4E9",
    "CTA-NoEarlyExit": "#009E73",
    "CTA-NoSwapPricing": "#F0E442",
    "CTA-NoQueueStagger": "#332288",
    "CTA-No2ThreadCap": "#882255",
    "CTA-ZeroBid": "#44AA99",
}


def _apply_ieee_style() -> None:
    plt.rcParams.update(
        {
            "font.size": 8.5,
            "axes.titlesize": 9.5,
            "axes.labelsize": 8.5,
            "xtick.labelsize": 7.5,
            "ytick.labelsize": 7.5,
            "legend.fontsize": 7.2,
            "figure.dpi": 150,
            "savefig.dpi": 300,
            "axes.grid": True,
            "grid.alpha": 0.3,
            "axes.spines.top": False,
            "axes.spines.right": False,
        }
    )


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open("r", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def _save(fig: plt.Figure, out_dir: Path, stem: str) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = [out_dir / f"{stem}.png", out_dir / f"{stem}.pdf"]
    for p in paths:
        fig.savefig(p, bbox_inches="tight")
    plt.close(fig)
    return paths


def plot_system_architecture(hil_sites_dir: Path, out_dir: Path) -> list[Path] | None:
    """Fig. 1: Flat 2D IEEE-style closed-loop CTA-Dispatch & shared edge-gateway HIL diagram."""
    sample_imgs = [
        hil_sites_dir / "site_00_pos" / "view_0.jpg",
        hil_sites_dir / "site_00_pos" / "view_1.jpg",
    ]
    pkg_dir = Path(__file__).resolve().parents[1] / "weights" / "yolo26n_pothole_640_ncnn_model"
    if not all(p.is_file() for p in sample_imgs) or not pkg_dir.exists():
        return None

    blue, blue_bg, blue_pill = "#0072B2", "#F2F7FC", "#E6F1FA"
    green, green_bg, green_pill = "#009E73", "#F1FAF7", "#DCFCE7"
    orange, orange_bg = "#D55E00", "#FFF8EB"
    amber, cyan_pill = "#E69F00", "#E5F6FD"
    indigo, indigo_bg = "#332288", "#F4F6FB"
    text_col, muted_col, border_grey = "#1E293B", "#475569", "#CBD5E1"

    try:
        runner = _build_runner(
            pkg_dir,
            "cpu",
            640,
            prefer_ncnn=True,
            conf_thresholds=dict(INFER.conf_thresholds),
            iou_thres=INFER.iou,
        )
    except Exception:
        runner = _build_runner(
            pkg_dir,
            "cpu",
            640,
            prefer_ncnn=False,
            conf_thresholds=dict(INFER.conf_thresholds),
            iou_thres=INFER.iou,
        )

    det_results: list[tuple[list[dict[str, Any]], int, int]] = []
    valid_classes = set(DATA.classes)
    for p in sample_imgs:
        with Image.open(p) as im:
            w, h = im.size
        dets = [d for d in runner(p) if d["cls"] in valid_classes]
        det_results.append((dets, w, h))

    def _round_box(
        ax: plt.Axes,
        x: float,
        y: float,
        w: float,
        h: float,
        *,
        fc: str = "#FFFFFF",
        ec: str = border_grey,
        lw: float = 1.05,
        ls: str = "-",
        rounding: float = 0.6,
        zorder: int = 2,
    ) -> None:
        ax.add_patch(
            patches.FancyBboxPatch(
                (x, y),
                w,
                h,
                boxstyle=f"round,pad=0.0,rounding_size={rounding}",
                facecolor=fc,
                edgecolor=ec,
                linewidth=lw,
                linestyle=ls,
                zorder=zorder,
            )
        )

    def _badge(ax: plt.Axes, cx: float, cy: float, num: str, color: str, r: float = 0.92) -> None:
        ax.add_patch(patches.Circle((cx, cy), r, facecolor=color, edgecolor="none", zorder=6))
        ax.text(
            cx,
            cy - 0.03,
            num,
            color="#FFFFFF",
            fontsize=8.2,
            fontweight="bold",
            ha="center",
            va="center",
            zorder=7,
        )

    def _arrow(
        ax: plt.Axes,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        *,
        color: str = text_col,
        lw: float = 1.5,
        ms: float = 10.5,
        zorder: int = 5,
    ) -> None:
        ax.add_patch(
            patches.FancyArrowPatch(
                (x0, y0),
                (x1, y1),
                arrowstyle="-|>",
                mutation_scale=ms,
                linewidth=lw,
                color=color,
                shrinkA=0.0,
                shrinkB=0.0,
                zorder=zorder,
            )
        )

    def _drone_icon(ax: plt.Axes, cx: float, cy: float, scale: float = 0.68) -> None:
        for dx, dy in [(-1, -1), (-1, 1), (1, -1), (1, 1)]:
            ax.plot([cx, cx + dx * scale], [cy, cy + dy * scale], color=blue, lw=1.25, zorder=7)
            ax.add_patch(
                patches.Circle(
                    (cx + dx * scale, cy + dy * scale),
                    scale * 0.42,
                    facecolor="#FFFFFF",
                    edgecolor=blue,
                    lw=0.9,
                    zorder=8,
                )
            )
        ax.add_patch(
            patches.FancyBboxPatch(
                (cx - scale * 0.32, cy - scale * 0.45),
                scale * 0.64,
                scale * 0.90,
                boxstyle="round,pad=0.0,rounding_size=0.16",
                facecolor=blue,
                edgecolor=blue,
                lw=0.55,
                zorder=9,
            )
        )

    def _place_thumb(
        ax: plt.Axes,
        img_path: Path,
        dets: list[dict[str, Any]],
        orig_w: int,
        orig_h: int,
        x0: float,
        y0: float,
        size: float,
        label: str,
    ) -> None:
        crop_pad = 72
        x_min, y_min = crop_pad, crop_pad
        x_max, y_max = orig_w - crop_pad, orig_h - crop_pad
        crop_w, crop_h = x_max - x_min, y_max - y_min
        with Image.open(img_path) as im:
            cropped = np.asarray(im.convert("RGB").crop((x_min, y_min, x_max, y_max)))
        ax.imshow(cropped, extent=(x0, x0 + size, y0, y0 + size), origin="upper", zorder=4, aspect="auto")
        ax.add_patch(patches.Rectangle((x0, y0), size, size, fill=False, edgecolor=text_col, linewidth=0.95, zorder=6))
        drawn = 0
        for d in dets:
            bx1, by1, bx2, by2 = d["box_xyxy"]
            ix1, iy1, ix2, iy2 = max(x_min, bx1), max(y_min, by1), min(x_max, bx2), min(y_max, by2)
            if ix2 <= ix1 + 32 or iy2 <= iy1 + 32:
                continue
            rx = x0 + ((ix1 - x_min) / crop_w) * size
            ry = y0 + (1.0 - (iy2 - y_min) / crop_h) * size
            rw = ((ix2 - ix1) / crop_w) * size
            rh = ((iy2 - iy1) / crop_h) * size
            ax.add_patch(patches.Rectangle((rx, ry), rw, rh, fill=False, edgecolor="#FF5A1F", linewidth=1.25, zorder=7))
            drawn += 1
            if drawn >= 3:
                break
        ax.text(
            x0 + size / 2.0,
            y0 + size + 0.4,
            label,
            fontsize=8.0,
            fontweight="bold",
            color=text_col,
            ha="center",
            va="bottom",
            zorder=7,
        )

    plt.rcParams.update(
        {
            "font.family": "sans-serif",
            "font.sans-serif": ["DejaVu Sans", "Arial", "Helvetica"],
            "mathtext.fontset": "dejavusans",
        }
    )

    fig = plt.figure(figsize=(10.2, 3.05), facecolor="#FFFFFF")
    ax = fig.add_axes([0.0, 0.0, 1.0, 1.0])
    ax.set_xlim(0, 102)
    ax.set_ylim(0, 30.5)
    ax.set_aspect("equal")
    ax.axis("off")

    # Zone 1: Simulated Urban UAV Fleet (dashed blue)
    _round_box(ax, 0.4, 10.6, 48.4, 19.5, fc=blue_bg, ec=blue, lw=1.55, ls="--", rounding=0.85, zorder=1)
    ax.text(
        1.6,
        28.9,
        "SIMULATED URBAN UAV FLEET  (District 1, HCMC)",
        fontsize=9.1,
        fontweight="bold",
        color=blue,
        ha="left",
        va="center",
        zorder=5,
    )

    # Card 1: Report Burst & Base Swap Hub
    _round_box(ax, 1.4, 11.4, 15.0, 16.3, rounding=0.65)
    _badge(ax, 2.95, 26.35, "1", blue)
    ax.text(
        4.4,
        26.35,
        "Report Burst",
        fontsize=8.6,
        fontweight="bold",
        color=text_col,
        ha="left",
        va="center",
        zorder=5,
    )
    ox, oy, ow, oh = 2.6, 19.8, 12.6, 4.5
    for (x0, y0), (x1, y1) in [
        [(ox + 0.45, oy + 0.55), (ox + ow - 0.55, oy + oh - 0.45)],
        [(ox + 0.55, oy + oh * 0.68), (ox + ow - 0.45, oy + oh * 0.34)],
        [(ox + ow * 0.32, oy + 0.25), (ox + ow * 0.48, oy + oh - 0.25)],
        [(ox + ow * 0.72, oy + 0.25), (ox + ow * 0.62, oy + oh - 0.3)],
    ]:
        ax.plot([x0, x1], [y0, y1], color="#94A3B8", lw=1.15, zorder=3)
    for px, py in [
        (ox + ow * 0.30, oy + oh * 0.62),
        (ox + ow * 0.69, oy + oh * 0.72),
        (ox + ow * 0.55, oy + oh * 0.30),
    ]:
        ax.scatter([px], [py], s=28, color=orange, edgecolor="#FFFFFF", linewidth=0.7, zorder=5)
    ax.scatter([ox + ow * 0.20], [oy + oh * 0.25], s=38, marker="^", color=blue, zorder=5)
    ax.text(
        8.9,
        18.75,
        "Urban road reports",
        fontsize=7.8,
        color=muted_col,
        ha="center",
        va="top",
        zorder=5,
    )
    ax.plot([2.6, 15.2], [16.35, 16.35], color=border_grey, lw=0.9, zorder=3)
    ax.text(
        8.9,
        15.25,
        "Base Swap Hub",
        fontsize=8.1,
        fontweight="bold",
        color=text_col,
        ha="center",
        va="top",
        zorder=5,
    )
    ax.text(
        8.9,
        13.5,
        "Battery swap & RTH",
        fontsize=7.7,
        color=muted_col,
        ha="center",
        va="top",
        zorder=5,
    )

    _arrow(ax, 16.4, 19.55, 18.2, 19.55, color=blue)

    # Card 2: Multi-View Orbit & Early Exit (+EE)
    _round_box(ax, 18.2, 11.4, 29.6, 16.3, rounding=0.65)
    _badge(ax, 19.75, 26.35, "2", blue)
    ax.text(
        21.2,
        26.35,
        "Multi-View Orbit (+EE)",
        fontsize=8.6,
        fontweight="bold",
        color=text_col,
        ha="left",
        va="center",
        zorder=5,
    )
    ocx, ocy, orad = 23.5, 20.1, 2.95
    ax.add_patch(patches.Circle((ocx, ocy), orad, facecolor="none", edgecolor=blue, lw=1.15, ls="--", zorder=3))
    ax.add_patch(
        patches.Rectangle(
            (ocx - 0.85, ocy - 0.85), 1.7, 1.7, facecolor="#64748B", edgecolor=text_col, lw=0.65, zorder=3
        )
    )
    ax.plot([ocx - 0.58, ocx + 0.58], [ocy, ocy], color="#FFFFFF", lw=0.85, ls="--", zorder=4)
    for k in range(8):
        ang = np.deg2rad(145 - k * 45)
        wx, wy = ocx + orad * np.cos(ang), ocy + orad * np.sin(ang)
        if k in (0, 1):
            ax.scatter([wx], [wy], s=32, color=green, edgecolor="#FFFFFF", linewidth=0.7, zorder=6)
        else:
            ax.scatter([wx], [wy], s=26, facecolor="#FFFFFF", edgecolor="#94A3B8", linewidth=1.0, zorder=5)
    _drone_icon(ax, ocx + orad * np.cos(np.deg2rad(100)), ocy + orad * np.sin(np.deg2rad(100)))
    ax.text(
        ocx,
        15.85,
        "Hit: 1, 2\nSkip: 3..8",
        fontsize=7.6,
        color=muted_col,
        ha="center",
        va="top",
        linespacing=1.32,
        zorder=5,
    )
    _place_thumb(ax, sample_imgs[0], det_results[0][0], det_results[0][1], det_results[0][2], 29.5, 15.8, 7.5, "k = 1")
    _place_thumb(ax, sample_imgs[1], det_results[1][0], det_results[1][1], det_results[1][2], 38.7, 15.8, 7.5, "k = 2")
    ax.text(
        37.85,
        14.1,
        "2 strong hits \u21d2 Early Exit",
        fontsize=8.1,
        fontweight="bold",
        color=green,
        ha="center",
        va="top",
        zorder=5,
    )

    # Cross-boundary Wireless Relay Bridge (RC + MSDK chip on O3 -> LAN link)
    by = 23.1
    ax.plot([47.8, 49.8], [by, by], color=blue, lw=1.65, zorder=4)
    _round_box(ax, 49.8, by - 1.3, 7.4, 2.6, fc=blue_pill, ec=blue, lw=1.15, rounding=0.45, zorder=5)
    ax.text(53.5, by, "RC + MSDK", fontsize=7.6, fontweight="bold", color=blue, ha="center", va="center", zorder=6)
    for rad in (0.9, 1.45, 2.0):
        ax.add_patch(
            patches.Arc(
                (53.5, by + 1.35), rad * 2.0, rad * 1.4, angle=0, theta1=38, theta2=142, color=green, lw=1.2, zorder=5
            )
        )
    _arrow(ax, 57.2, by, 59.4, by, color=green, lw=1.95, ms=11.0, zorder=6)
    ax.text(
        53.5,
        by - 2.05,
        "O3 \u2192 LAN",
        fontsize=7.9,
        fontweight="bold",
        color=green,
        ha="center",
        va="top",
        zorder=6,
    )

    # Zone 2: Physical Shared Edge-Gateway HIL (solid green)
    _round_box(ax, 58.3, 10.6, 43.3, 19.5, fc=green_bg, ec=green, lw=1.7, rounding=0.85, zorder=1)
    ax.text(
        59.5,
        28.9,
        "PHYSICAL EDGE-GATEWAY HIL  (Raspberry Pi 3B V1.2)",
        fontsize=9.0,
        fontweight="bold",
        color=green,
        ha="left",
        va="center",
        zorder=5,
    )

    # Card 3: Shared FIFO Queue
    _round_box(ax, 59.4, 18.5, 15.0, 9.2, rounding=0.65)
    _badge(ax, 60.95, 26.35, "3", green)
    ax.text(
        62.4,
        26.35,
        "Shared FIFO",
        fontsize=8.6,
        fontweight="bold",
        color=text_col,
        ha="left",
        va="center",
        zorder=5,
    )
    for idx, sc in enumerate([blue, amber, green, "#FFFFFF", "#FFFFFF"]):
        sx, sy = 60.98 + idx * 2.45, 21.2
        ax.add_patch(
            patches.FancyBboxPatch(
                (sx, sy),
                2.05,
                2.9,
                boxstyle="round,pad=0.0,rounding_size=0.28",
                facecolor=sc,
                edgecolor=text_col if idx < 3 else "#94A3B8",
                lw=0.9,
                ls="-" if idx < 3 else "--",
                zorder=4,
            )
        )
    ax.text(
        66.9,
        19.75,
        "Single-server ($q$)",
        fontsize=7.8,
        color=muted_col,
        ha="center",
        va="center",
        zorder=5,
    )

    _arrow(ax, 74.4, 23.1, 76.2, 23.1, color=text_col)

    # YOLO26n (NCNN) Worker Modes
    _round_box(ax, 76.2, 18.5, 24.4, 9.2, rounding=0.65)
    ax.text(
        77.4,
        26.35,
        "YOLO26n (NCNN)",
        fontsize=8.6,
        fontweight="bold",
        color=text_col,
        ha="left",
        va="center",
        zorder=5,
    )
    for py, pfc, pec, ptxt in [
        (23.40, blue_pill, blue, "640 px \u00b7 4T  (Default)"),
        (21.22, cyan_pill, "#0284C7", "320 px \u00b7 4T  (Queue load)"),
        (19.05, green_pill, green, "320 px \u00b7 2T/1T  (Thermal cap)"),
    ]:
        _round_box(ax, 77.2, py, 22.4, 1.82, fc=pfc, ec=pec, lw=0.9, rounding=0.4, zorder=3)
        ax.text(
            88.4,
            py + 0.91,
            ptxt,
            fontsize=7.6,
            fontweight="bold",
            color=text_col,
            ha="center",
            va="center",
            zorder=4,
        )

    # Card 4: Adaptive-GW Controller (orange highlight)
    _round_box(ax, 59.4, 11.4, 41.2, 5.1, fc=orange_bg, ec=orange, lw=1.35, rounding=0.65)
    _badge(ax, 60.95, 15.35, "4", orange)
    ax.text(
        62.4,
        15.35,
        "Adaptive-GW Controller",
        fontsize=8.6,
        fontweight="bold",
        color=text_col,
        ha="left",
        va="center",
        zorder=5,
    )
    ax.text(
        60.6,
        14.25,
        "\u2022 Scale 640 \u2192 320 px & cap CPU (2T/1T) on queue/heat\n"
        "\u2022 Escalate uncertain frames to 640 px if cool & idle",
        fontsize=7.75,
        color=text_col,
        ha="left",
        va="top",
        linespacing=1.28,
        zorder=5,
    )

    _arrow(ax, 66.9, 18.5, 66.9, 16.5, color=muted_col, lw=1.3, ms=9.0)
    ax.text(67.7, 17.5, "$q$", fontsize=8.0, fontweight="bold", color=text_col, ha="left", va="center", zorder=5)
    _arrow(ax, 83.2, 16.5, 83.2, 18.5, color=orange, lw=1.4, ms=9.0)
    ax.text(
        84.0,
        17.5,
        "$(r, \\theta)$",
        fontsize=8.0,
        fontweight="bold",
        color=orange,
        ha="left",
        va="center",
        zorder=5,
    )
    _arrow(ax, 93.8, 18.5, 93.8, 16.5, color=green, lw=1.3, ms=9.0)
    ax.text(94.6, 17.5, "$T(t)$", fontsize=8.0, fontweight="bold", color=green, ha="left", va="center", zorder=5)

    # Zone 3: Closed-Loop Single-Stop Diversion Dispatcher (solid indigo)
    _round_box(ax, 4.5, 0.4, 93.0, 7.8, fc=indigo_bg, ec=indigo, lw=1.6, rounding=0.85, zorder=1)
    _badge(ax, 6.3, 7.0, "5", indigo)
    ax.text(
        7.8,
        7.0,
        "SINGLE-STOP DIVERSION DISPATCHER  (SSD+EE+GW)",
        fontsize=9.1,
        fontweight="bold",
        color=indigo,
        ha="left",
        va="center",
        zorder=5,
    )

    _round_box(ax, 5.8, 1.0, 43.4, 4.75, rounding=0.6)
    ax.text(
        7.1,
        4.75,
        "Arrival-First Single-Stop Dispatch",
        fontsize=8.6,
        fontweight="bold",
        color=text_col,
        ha="left",
        va="center",
        zorder=5,
    )
    ax.text(
        7.1,
        3.8,
        "Mid-air chaining & mid-return diversion (no batching)\n"
        "Earliest-arrival assignment with battery RTH check",
        fontsize=7.85,
        color=muted_col,
        ha="left",
        va="top",
        linespacing=1.28,
        zorder=5,
    )

    _arrow(ax, 52.8, 3.38, 49.2, 3.38, color=indigo, lw=1.65, ms=11.0)

    _round_box(ax, 52.8, 1.0, 43.4, 4.75, rounding=0.6)
    ax.text(
        54.1,
        4.75,
        "Coupled Gateway & Energy State",
        fontsize=8.6,
        fontweight="bold",
        color=text_col,
        ha="left",
        va="center",
        zorder=5,
    )
    ax.text(
        54.1,
        3.8,
        "Projects shared FIFO wait & SoC heat (Eqs. 1\u20132)\n"
        "Couples hover dwell to battery & swap feasibility",
        fontsize=7.85,
        color=muted_col,
        ha="left",
        va="top",
        linespacing=1.28,
        zorder=5,
    )

    # Closed-loop cross-zone feedback arrows
    _arrow(ax, 18.0, 8.2, 18.0, 10.6, color=indigo, lw=1.7, ms=11.0)
    ax.text(
        18.9,
        9.4,
        "Chain / divert task",
        fontsize=8.1,
        fontweight="bold",
        color=indigo,
        ha="left",
        va="center",
        zorder=6,
    )
    _arrow(ax, 38.0, 10.6, 38.0, 8.2, color=blue, lw=1.65, ms=11.0)
    ax.text(
        38.9,
        9.4,
        "Dwell \u2192 SoC",
        fontsize=8.1,
        fontweight="bold",
        color=blue,
        ha="left",
        va="center",
        zorder=6,
    )
    _arrow(ax, 79.5, 10.6, 79.5, 8.2, color=green, lw=1.65, ms=11.0)
    ax.text(
        80.4,
        9.4,
        "Live $q, T(t)$",
        fontsize=8.1,
        fontweight="bold",
        color=green,
        ha="left",
        va="center",
        zorder=6,
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    paths = [out_dir / "fig1_system_architecture.png", out_dir / "fig1_system_architecture.pdf"]
    fig.savefig(paths[0], dpi=350, bbox_inches="tight", pad_inches=0.04)
    fig.savefig(paths[1], bbox_inches="tight", pad_inches=0.04)
    plt.close(fig)
    _apply_ieee_style()
    return paths


def plot_pi_thermal_characterization(
    pi_logs_dir: Path,
    out_dir: Path,
    *,
    thermal_json: Path | None = None,
) -> list[Path] | None:
    """Fig. 2: Physical Pi 3B V1.2 open-air vs. sealed-box thermal, latency & c=3 queue characterization."""
    all_csvs = sorted(pi_logs_dir.glob("pi_stage1_*.csv"))
    local_all = [
        p
        for p in all_csvs
        if "http" not in p.name
        and "cooldown" not in p.name
        and "idle" not in p.name
        and (p.name.endswith("_640.csv") or p.name.endswith("_320.csv") or p.name.endswith("_320_2t.csv"))
    ]
    yolo26_openair = [p for p in local_all if "yolo26n_openair" in p.name]
    yolo26_local = [p for p in local_all if "yolo26n" in p.name and "enclosed" not in p.name]
    csvs = yolo26_openair if yolo26_openair else (yolo26_local if yolo26_local else local_all)

    enclosed_specs = (
        (pi_logs_dir / "pi_stage1_yolo26n_enclosed_320_4t.csv", "Box 320 4T", "#882255", "--"),
        (pi_logs_dir / "pi_stage1_yolo26n_enclosed_320_2t.csv", "Box 320 2T", "#AA4499", "-."),
        (pi_logs_dir / "pi_stage1_yolo26n_enclosed_320_1t.csv", "Box 320 1T", "#E69F00", "-"),
    )
    enclosed_csvs = [item for item in enclosed_specs if item[0].is_file()]
    if not csvs and not enclosed_csvs:
        return None

    has_yolo26 = bool(yolo26_openair or yolo26_local)
    http_csvs = [
        p for p in all_csvs if "http_c3_" in p.name and ("yolo26n" in p.name if has_yolo26 else True)
    ]

    fig, axes = plt.subplots(2, 2 if http_csvs else 1, figsize=(7.4 if http_csvs else 6.8, 4.4), squeeze=False)
    ax_t, ax_l = axes[0, 0], axes[1, 0]

    for path in csvs:
        rows = _read_csv(path)
        if not rows:
            continue
        t_min = [float(r["elapsed_s"]) / 60.0 for r in rows]
        lat_ms = [float(r["latency_ms"]) for r in rows]
        temps = [float(r["temp_c"]) if r["temp_c"] not in ("", "None") else np.nan for r in rows]
        if path.name.endswith("_320_2t.csv"):
            lbl, color = "Open 320 2T", "#009E73"
        elif path.name.endswith("_640.csv"):
            lbl, color = "Open 640 4T", "#D55E00"
        else:
            lbl, color = "Open 320 4T", "#0072B2"
        ax_t.plot(t_min, temps, label=lbl, color=color, linewidth=1.35)
        ax_l.plot(t_min, lat_ms, label=lbl, color=color, linewidth=1.0, alpha=0.85)

    for enc_path, lbl, color, ls in enclosed_csvs:
        rows = _read_csv(enc_path)
        if not rows:
            continue
        t_min = [float(r["elapsed_s"]) / 60.0 for r in rows]
        lat_ms = [float(r["latency_ms"]) for r in rows]
        temps = [float(r["temp_c"]) if r["temp_c"] not in ("", "None") else np.nan for r in rows]
        ax_t.plot(t_min, temps, label=lbl, color=color, linestyle=ls, linewidth=1.45)
        ax_l.plot(t_min, lat_ms, label=lbl, color=color, linestyle=ls, linewidth=1.05, alpha=0.88)

    if thermal_json is not None and thermal_json.is_file():
        tp = json.loads(thermal_json.read_text(encoding="utf-8"))
        tau = max(1.0, float(tp.get("tau_th_s", 180.0)))
        t_amb = float(tp.get("t_ambient_c", 25.0))
        for path in csvs:
            rows = _read_csv(path)
            if not rows or rows[0].get("temp_c") in ("", "None", None):
                continue
            if path.name.endswith("_320_2t.csv"):
                dt_key = "dt_320_2t_c"
            elif path.name.endswith("_640.csv"):
                dt_key = "dt_640_c"
            else:
                dt_key = "dt_320_c"
            t0 = float(rows[0]["temp_c"])
            t_s = np.asarray([float(r["elapsed_s"]) for r in rows], dtype=float)
            t_inf = t_amb + float(tp.get(dt_key, 45.0))
            pred = t_inf + (t0 - t_inf) * np.exp(-(t_s - t_s[0]) / tau)
            ax_t.plot(
                t_s / 60.0,
                pred,
                linestyle="--",
                linewidth=0.9,
                color="#333333",
                alpha=0.75,
                label="RC ODE fit" if path.name.endswith("_640.csv") else None,
            )

    ax_t.axhline(80.0, color="#CC0000", linestyle=":", linewidth=1.0, label="80 °C throttle")
    ax_t.set_ylim(47.0, 88.0)
    ax_t.set_ylabel("SoC Temp (°C)")
    ax_t.set_title("Open-Air vs. Sealed Box (25 °C Room)")
    ax_t.legend(loc="lower right", fontsize=5.8, frameon=True, ncol=2)
    ax_l.set_ylabel("Inference Latency (ms)")
    ax_l.set_xlabel("Sustained Burst Time (min)")

    if http_csvs:
        ax_ht, ax_hq = axes[0, 1], axes[1, 1]
        for path in http_csvs:
            rows = _read_csv(path)
            if not rows:
                continue
            t_min = [float(r["elapsed_s"]) / 60.0 for r in rows]
            temps = [float(r["temp_c"]) if r["temp_c"] not in ("", "None") else np.nan for r in rows]
            q_ms = [float(r.get("queue_wait_ms") or 0.0) for r in rows]
            res = 640 if path.name.endswith("_640.csv") else 320
            color = "#D55E00" if res == 640 else "#0072B2"
            ax_ht.plot(t_min, temps, label=f"HTTP c=3 ({res} px)", color=color, linewidth=1.4)
            ax_hq.plot(t_min, q_ms, label=f"HTTP c=3 ({res} px)", color=color, linewidth=1.0, alpha=0.85)
        ax_ht.axhline(80.0, color="#CC0000", linestyle=":", linewidth=1.0)
        ax_ht.set_title("Shared HTTP Gateway (c=3)")
        ax_ht.legend(loc="lower right", fontsize=7.0, frameon=True)
        ax_hq.set_ylabel("FIFO Queue Wait (ms)")
        ax_hq.set_xlabel("Concurrent Burst Time (min)")

    fig.suptitle("Raspberry Pi 3B V1.2 Open-Air & Sealed-Enclosure Characterization", y=1.01, fontsize=9.5)
    fig.tight_layout()
    return _save(fig, out_dir, "fig2_pi_thermal_characterization")


def plot_live_hil_comparison(live_hil_dir: Path, out_dir: Path) -> list[Path] | None:
    """Fig. 7: Live LAN HIL comparison (`Static-640` vs `EarlyExit-640` vs `Adaptive-GW`)."""
    modes = (
        ("static_640", "Static-640", "#D55E00"),
        ("early_exit_640", "EarlyExit-640", "#009E73"),
        ("cta_adaptive", "Adaptive-GW", "#0072B2"),
    )
    # Auto-detect all completed repeat indices (r1..rK); fall back to single-run CSVs if absent.
    rep_indices: list[int] = []
    for p in sorted(live_hil_dir.glob("live_hil_static_640_r*.csv")):
        stem = p.stem
        if stem.endswith("_orbits") or stem.endswith("_health"):
            continue
        tail = stem.split("_r")[-1]
        if tail.isdigit():
            rep_indices.append(int(tail))
    rep_indices = sorted(set(rep_indices))
    has_repeats = bool(rep_indices)
    if not has_repeats and not (live_hil_dir / "live_hil_static640.csv").is_file():
        return None

    summary_json = live_hil_dir / "live_hil_summary.json"
    cfg_meta = json.loads(summary_json.read_text(encoding="utf-8")).get("config", {}) if summary_json.is_file() else {}
    n_sites_lbl = cfg_meta.get("total_sites_in_manifest") or cfg_meta.get("n_surveys") or 20
    conc_lbl = cfg_meta.get("concurrency", 3)

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(6.8, 4.3), sharex=True)
    if has_repeats:
        max_ts: list[float] = []
        for m, _, _ in modes:
            for rep in rep_indices:
                h_path = live_hil_dir / f"live_hil_{m}_r{rep}_health.csv"
                f_path = live_hil_dir / f"live_hil_{m}_r{rep}.csv"
                src_rows = _read_csv(h_path if h_path.is_file() else f_path)
                if src_rows:
                    max_ts.append(float(src_rows[-1]["elapsed_s"]))
        t_horizon = float(np.median(max_ts)) if max_ts else 165.0
        grid_t = np.linspace(0.0, t_horizon, 90)
        use_ci = len(rep_indices) >= 4
        band_lbl = "mean ± 95% CI" if use_ci else "mean ± SD"
        for m, lbl, color in modes:
            temp_curves: list[np.ndarray] = []
            lat_x: list[float] = []
            lat_y: list[float] = []
            for rep in rep_indices:
                h_path = live_hil_dir / f"live_hil_{m}_r{rep}_health.csv"
                f_path = live_hil_dir / f"live_hil_{m}_r{rep}.csv"
                src_rows = _read_csv(h_path if h_path.is_file() else f_path)
                if src_rows:
                    ts = np.asarray([float(r["elapsed_s"]) for r in src_rows], dtype=float)
                    ys = np.asarray(
                        [float(r["temp_c"]) if r["temp_c"] not in ("", "None") else np.nan for r in src_rows],
                        dtype=float,
                    )
                    valid = ~np.isnan(ys)
                    if np.any(valid):
                        interp_y = np.interp(grid_t, ts[valid], ys[valid])
                        temp_curves.append(interp_y)
                if rep == rep_indices[0] and f_path.is_file():
                    f_rows = _read_csv(f_path)
                    lat_x = [float(r["elapsed_s"]) for r in f_rows if float(r["elapsed_s"]) <= t_horizon]
                    lat_y = [
                        (float(r["latency_ms"]) + float(r.get("queue_wait_ms") or 0.0)) / 1000.0
                        for r in f_rows
                        if float(r["elapsed_s"]) <= t_horizon
                    ]
            if temp_curves:
                mat = np.vstack(temp_curves)
                mean_t = np.mean(mat, axis=0)
                if use_ci and mat.shape[0] > 1:
                    t_crit = float(student_t.ppf(0.975, df=mat.shape[0] - 1))
                    half_w = t_crit * np.std(mat, axis=0, ddof=1) / np.sqrt(mat.shape[0])
                else:
                    half_w = np.std(mat, axis=0)
                ax1.plot(grid_t, mean_t, label=f"{lbl} ({band_lbl})", color=color, linewidth=1.6)
                ax1.fill_between(grid_t, mean_t - half_w, mean_t + half_w, color=color, alpha=0.18)
            if lat_x:
                ax2.plot(lat_x, lat_y, label=f"{lbl} (repeat 1)", color=color, linewidth=1.1, alpha=0.88)
    else:
        for fname, lbl, color in (
            ("live_hil_static640.csv", "Static-640 (Live Pi HIL)", "#D55E00"),
            ("live_hil_cta.csv", "Adaptive-GW (Live Pi HIL)", "#0072B2"),
        ):
            rows = _read_csv(live_hil_dir / fname)
            if not rows:
                continue
            ts = [float(r["elapsed_s"]) for r in rows]
            temps = [float(r["temp_c"]) if r["temp_c"] not in ("", "None") else np.nan for r in rows]
            tot_s = [(float(r["latency_ms"]) + float(r.get("queue_wait_ms") or 0.0)) / 1000.0 for r in rows]
            ax1.plot(ts, temps, label=f"{lbl} ({len(rows)} frames)", color=color, linewidth=1.5)
            ax2.plot(ts, tot_s, label=lbl, color=color, linewidth=1.2, alpha=0.88)

    ax1.axhline(80.0, color="#CC0000", linestyle="--", linewidth=1.0, label="Throttle onset (80 °C)")
    ax1.axhline(72.0, color="#E69F00", linestyle=":", linewidth=1.0, label="Governor warn (72 °C)")
    ax1.set_ylim(47.0, 88.0)
    ax1.set_ylabel("Measured Pi Temp (°C)")
    n_rep_lbl = len(rep_indices) if has_repeats else 1
    ax1.set_title(f"Live LAN HIL ({n_sites_lbl} Aerial Sites, c={conc_lbl}, {n_rep_lbl} Repeats)")
    ax1.legend(loc="upper left", fontsize=6.8, frameon=True, ncol=2)
    ax2.set_ylabel("Frame Service + Queue (s)")
    ax2.set_xlabel("Wall-Clock HIL Window (s)")
    fig.tight_layout()
    return _save(fig, out_dir, "fig7_live_hil_validation")


def plot_gateway_trace_comparison(trace_json: Path, out_dir: Path) -> list[Path] | None:
    """Fig. 3: Shared gateway temp & queue wait trace (`Insertion-640` vs `Insertion-640+EE` vs `SSD+EE+GW`)."""
    if not trace_json.is_file():
        return None
    bundle: dict[str, Any] = json.loads(trace_json.read_text(encoding="utf-8"))
    if not bundle:
        return None

    # Prefer sustained tropical traces if present; otherwise fall back to legacy keys.
    candidates = [
        ("osm_tropical_sustained__Insertion-640", "Insertion-640"),
        ("osm_tropical_sustained__Insertion-640+EE", "Insertion-640+EE"),
        ("osm_tropical_sustained__Insertion+EE+GW", "Insertion+EE+GW"),
        ("osm_tropical_sustained__CTA-Dispatch", "SSD+EE+GW"),
    ]
    selected = [(k, lbl) for k, lbl in candidates if k in bundle]
    if not selected:
        selected = [
            (k, "SSD+EE+GW" if k == "CTA-Dispatch" else k)
            for k in ("Insertion-640", "CTA-Dispatch")
            if k in bundle
        ]
    if not selected:
        return None

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(6.8, 4.3), sharex=True)
    for key, pol in selected:
        pts = bundle[key]["gateway_trace"]
        ts = [p["t_s"] / 60.0 for p in pts]
        temps = [p["temp_c"] for p in pts]
        q_wait = [p["queue_wait_s"] for p in pts]
        ax1.plot(ts, temps, label=pol, color=_COLORS.get(pol, "#333333"), linewidth=1.5)
        ax2.step(ts, q_wait, where="post", label=pol, color=_COLORS.get(pol, "#333333"), linewidth=1.2)

    ax1.axhline(80.0, color="#CC0000", linestyle="--", linewidth=1.0, label="Throttle (80 °C)")
    ax1.axhline(72.0, color="#E69F00", linestyle=":", linewidth=1.0, label="Governor warn (72 °C)")
    ax1.set_ylim(54.0, 91.0)
    ax1.set_ylabel("Gateway Temp (°C)")
    ax1.set_title("Shared Pi Gateway Thermal & Queueing Dynamics (31 °C Sustained Tropical Burst)")
    ax1.legend(loc="upper right", ncol=3, frameon=True, fontsize=6.6)
    ax2.set_ylabel("Frame Queue Wait (s)")
    ax2.set_xlabel("Simulated Time (min)")
    fig.tight_layout()
    return _save(fig, out_dir, "fig3_gateway_trace_comparison")


def plot_pareto_frontier(
    summary_csv: Path,
    out_dir: Path,
    *,
    rho_csv: Path | None = None,
) -> list[Path] | None:
    """Fig. 4: Accuracy--responsiveness, accuracy--energy Pareto + rho sensitivity."""
    all_rows = _read_csv(summary_csv)
    rows = [r for r in all_rows if r["workload"] == "osm_tropical_sustained"]
    wl_title = "31 °C Sustained Tropical"
    if not rows:
        rows = [r for r in all_rows if r["workload"] == "osm_clustered_storm"]
        wl_title = "25 °C Clustered Storm"
    if not rows:
        return None
    main_pols = {
        "FIFO-Idle",
        "SSI-Auction",
        "SSI-Auction+EE",
        "SSI-Auction+EE+GW",
        "Insertion-640",
        "Insertion-640+EE",
        "Insertion+EE+GW",
        "Insertion-320",
        "CTA-Dispatch",
    }
    rows = [r for r in rows if r["policy"] in main_pols]
    disp_name = {"CTA-Dispatch": "SSD+EE+GW"}

    rho_rows = _read_csv(rho_csv) if (rho_csv is not None and rho_csv.is_file()) else []
    n_cols = 3 if rho_rows else 2
    fig, axes = plt.subplots(1, n_cols, figsize=(7.6 if n_cols == 3 else 7.2, 3.2))
    ax1, ax2 = axes[0], axes[1]
    for r in rows:
        pol = r["policy"]
        lbl = disp_name.get(pol, pol)
        color = _COLORS.get(pol, "#333333")
        marker = "*" if pol == "CTA-Dispatch" else ("D" if "+GW" in pol else "o")
        ms = 10 if pol == "CTA-Dispatch" else 5.5
        ax1.errorbar(
            float(r["mean_wait_s"]),
            float(r["f1"]),
            xerr=float(r["mean_wait_ci95"]),
            yerr=float(r["f1_ci95"]),
            fmt=marker,
            markersize=ms,
            color=color,
            label=lbl,
            capsize=2.5,
        )
        ax2.errorbar(
            float(r["battery_pct"]),
            float(r["f1"]),
            xerr=float(r["battery_ci95"]),
            yerr=float(r["f1_ci95"]),
            fmt=marker,
            markersize=ms,
            color=color,
            label=lbl,
            capsize=2.5,
        )

    ax1.set_ylim(0.82, 0.95)
    ax2.set_ylim(0.82, 0.95)
    ax1.set_xlabel("Mean Wait (s)")
    ax1.set_ylabel("Confirmation F1")
    ax1.set_title(f"F1 vs. Wait ({wl_title})")
    ax2.set_xlabel("Fleet Battery (%)")
    ax2.set_title("F1 vs. Energy")

    if rho_rows:
        ax3 = axes[2]
        rhos = sorted({float(r["rho"]) for r in rho_rows})
        for pol in ("Insertion-640", "Insertion-320", "SSI-Auction+EE", "Insertion+EE+GW", "CTA-Dispatch"):
            ys = []
            for rv in rhos:
                vals = [float(r["confirmation_f1"]) for r in rho_rows if r["policy"] == pol and float(r["rho"]) == rv]
                ys.append(float(np.mean(vals)) if vals else np.nan)
            if any(not np.isnan(y) for y in ys):
                ax3.plot(
                    rhos,
                    ys,
                    marker="o",
                    markersize=4,
                    linewidth=1.4,
                    color=_COLORS.get(pol, "#333"),
                    label=disp_name.get(pol, pol),
                )
        ax3.axvline(0.613, color="#475569", linestyle="--", linewidth=1.0, alpha=0.85)
        ax3.axvline(0.851, color="#94A3B8", linestyle=":", linewidth=1.0, alpha=0.85)
        ax3.set_ylim(0.82, 0.95)
        ax3.set_xlabel(r"Multi-View Corr. $\rho$")
        ax3.set_title(r"F1 vs. $\rho$ (Real vs. Warp)")

    handles, labels = ax1.get_legend_handles_labels()
    fig.legend(handles, labels, loc="lower center", ncol=5, bbox_to_anchor=(0.5, -0.15), frameon=True, fontsize=6.6)
    fig.tight_layout()
    return _save(fig, out_dir, "fig4_pareto_frontier")


def plot_ablation_and_scaleout(
    summary_csv: Path,
    scale_csv: Path,
    out_dir: Path,
    *,
    lambda_csv: Path | None = None,
) -> list[Path] | None:
    """Fig. 5: Unconfounded ablations (gateway vs dispatch) + scale-out / arrival-rate curves."""
    ab_order = [
        "CTA-Dispatch",
        "CTA-NoAdaptiveRes",
        "CTA-NoThermalTrig",
        "CTA-NoQueueTrig",
        "CTA-NoEarlyExit",
        "CTA-No2ThreadCap",
        "CTA-ZeroBid",
        "CTA-NoThermal",
        "CTA-NoSwapPricing",
        "CTA-NoQueueStagger",
    ]
    ab_short = {
        "CTA-Dispatch": "SSD+EE+GW",
        "CTA-NoAdaptiveRes": "No Adapt. Res.",
        "CTA-NoThermalTrig": "No Therm. Trig.",
        "CTA-NoQueueTrig": "No Queue Trig.",
        "CTA-NoEarlyExit": "No Early Exit",
        "CTA-No2ThreadCap": "No 2T Cap",
        "CTA-ZeroBid": "Zero Bid Wts.",
        "CTA-NoThermal": "No Thermal",
        "CTA-NoSwapPricing": "No Swap Price",
        "CTA-NoQueueStagger": "No Q. Stagger",
    }
    disp_name = {"CTA-Dispatch": "SSD+EE+GW"}
    all_sum = _read_csv(summary_csv)
    ab_pool = [r for r in all_sum if r["workload"] == "osm_tropical_sustained" and r["policy"] in ab_short]
    if not ab_pool:
        ab_pool = [r for r in all_sum if r["workload"] == "osm_clustered_storm" and r["policy"] in ab_short]
    by_pol = {r["policy"]: r for r in ab_pool}
    ab_rows = [by_pol[p] for p in ab_order[:7] if p in by_pol]
    if not ab_rows:
        ab_rows = [by_pol[p] for p in ab_order if p in by_pol]
    sc_rows = _read_csv(scale_csv)
    lam_rows = _read_csv(lambda_csv) if (lambda_csv is not None and lambda_csv.is_file()) else []
    if not ab_rows and not sc_rows:
        return None

    n_cols = 3 if lam_rows else 2
    fig, axes = plt.subplots(1, n_cols, figsize=(7.6 if n_cols == 3 else 7.4, 3.05))
    ax1, ax2 = axes[0], axes[1]
    if ab_rows:
        labels = [ab_short.get(r["policy"], r["policy"]) for r in ab_rows]
        x = np.arange(len(labels))
        waits = [float(r["mean_wait_s"]) for r in ab_rows]
        w_ci = [float(r["mean_wait_ci95"]) for r in ab_rows]
        throts = [float(r.get("throttled_pct") or 0.0) for r in ab_rows]
        b1 = ax1.bar(x - 0.18, waits, width=0.36, yerr=w_ci, capsize=2.2, color="#0072B2", label="Wait (s)")
        ax1_b = ax1.twinx()
        b2 = ax1_b.bar(x + 0.18, throts, width=0.36, color="#D55E00", alpha=0.88, label="Throttled (%)")
        ax1.set_xticks(x)
        ax1.set_xticklabels(labels, rotation=28, ha="right", fontsize=7.4)
        ax1.tick_params(axis="y", labelsize=8.0)
        ax1_b.tick_params(axis="y", labelsize=8.0)
        ax1.set_ylabel("Mean Wait (s)", fontsize=8.8, color="#0072B2")
        ax1_b.set_ylabel("Throttled (%)", fontsize=8.8, color="#D55E00")
        ax1.set_ylim(0, max(waits) * 1.32)
        ax1_b.set_ylim(0, max(5.0, max(throts) * 1.35))
        ax1.legend([b1, b2], ["Wait (s)", "Throttled (%)"], loc="upper left", fontsize=7.2, frameon=True)
        ax1.set_title("Ablation (31 °C Tropical)", fontsize=9.2)

    if sc_rows:
        trop_sc = [r for r in sc_rows if r.get("workload") == "osm_tropical_sustained"]
        use_sc = trop_sc if trop_sc else sc_rows
        by_pol_d: dict[tuple[str, int], list[float]] = {}
        for r in use_sc:
            by_pol_d.setdefault((r["policy"], int(r["drones"])), []).append(float(r["mean_wait_s"]))
        d_counts = sorted({int(r["drones"]) for r in use_sc})
        for pol in ("SSI-Auction+EE+GW", "Insertion-640+EE", "Insertion+EE+GW", "CTA-Dispatch"):
            ys, yerrs = [], []
            for d in d_counts:
                vals = by_pol_d.get((pol, d), [])
                if vals:
                    ys.append(float(np.mean(vals)))
                    yerrs.append(1.96 * float(np.std(vals, ddof=1) / np.sqrt(len(vals))) if len(vals) > 1 else 0.0)
            if ys:
                ax2.errorbar(
                    d_counts[: len(ys)],
                    ys,
                    yerr=yerrs,
                    marker="o",
                    markersize=4.5,
                    capsize=2.5,
                    linewidth=1.5,
                    linestyle="--" if "+GW" in pol else "-",
                    color=_COLORS.get(pol, "#333333"),
                    label=disp_name.get(pol, pol),
                )
        ax2.set_xticks(d_counts)
        ax2.tick_params(axis="both", labelsize=8.0)
        ax2.set_xlabel("Fleet Size (Drones)", fontsize=8.8)
        ax2.set_ylabel("Mean Wait (s)", fontsize=8.8)
        ax2.set_title("Fleet Scale-Out", fontsize=9.2)
        ax2.legend(loc="best", frameon=True, fontsize=7.0)

    if lam_rows:
        ax3 = axes[2]
        lams = sorted({float(r["lambda_rpm"]) for r in lam_rows})
        for pol in ("SSI-Auction+EE", "SSI-Auction+EE+GW", "Insertion-640+EE", "Insertion+EE+GW", "CTA-Dispatch"):
            vals_by_l = [
                [float(r["throttled_pct"]) for r in lam_rows if r["policy"] == pol and float(r["lambda_rpm"]) == lv]
                for lv in lams
            ]
            if any(vals_by_l):
                ys = [float(np.mean(v)) if v else np.nan for v in vals_by_l]
                ax3.plot(
                    lams,
                    ys,
                    marker="o",
                    markersize=4.5,
                    linewidth=1.5,
                    linestyle="--" if "+GW" in pol else "-",
                    color=_COLORS.get(pol, "#333"),
                    label=disp_name.get(pol, pol),
                )
        ax3.tick_params(axis="both", labelsize=8.0)
        ax3.set_xlabel(r"Arrival Rate $\lambda$ (rep/min)", fontsize=8.8)
        ax3.set_ylabel("Throttled Time (%)", fontsize=8.8)
        ax3.set_title(r"Throttling vs. $\lambda$ (31 °C)", fontsize=9.2)

    fig.tight_layout()
    return _save(fig, out_dir, "fig5_ablation_and_scaleout")


def plot_osm_trajectories(
    trace_json: Path,
    out_dir: Path,
    *,
    param_csv: Path | None = None,
) -> list[Path] | None:
    """Fig. 6: District 1 OSM road-sampled Euclidean flight paths + parameter/swap sensitivity."""
    if not trace_json.is_file():
        return None
    bundle = json.loads(trace_json.read_text(encoding="utf-8"))
    cta = bundle.get("osm_clustered_storm__CTA-Dispatch") or bundle.get("CTA-Dispatch")
    if not cta:
        return None

    nodes, src = load_road_nodes(DEFAULT_OSM_CACHE)
    p_rows = _read_csv(param_csv) if (param_csv is not None and param_csv.is_file()) else []
    fig, axes = plt.subplots(1, 2 if p_rows else 1, figsize=(7.4 if p_rows else 5.4, 3.6 if p_rows else 4.8))
    ax = axes[0] if p_rows else axes

    if nodes:
        ax.scatter(
            [p[1] for p in nodes],
            [p[0] for p in nodes],
            s=1.8,
            color="#CCCCCC",
            alpha=0.55,
            label=f"OSM road nodes ({len(nodes)})",
        )

    drone_colors = {"sim-uav-1": "#0072B2", "sim-uav-2": "#D55E00", "sim-uav-3": "#009E73"}
    drone_labels = {"sim-uav-1": "UAV 1", "sim-uav-2": "UAV 2", "sim-uav-3": "UAV 3"}
    plotted_drones: set[str] = set()
    for m in cta.get("mission_routes", []):
        did = m["drone_id"]
        route = m["route"]
        lons = [wp["lon"] for wp in route if wp.get("action") != "survey"]
        lats = [wp["lat"] for wp in route if wp.get("action") != "survey"]
        if len(lons) >= 2:
            lbl = drone_labels.get(did, did) if did not in plotted_drones else None
            plotted_drones.add(did)
            ax.plot(lons, lats, color=drone_colors.get(did, "#444444"), linewidth=1.3, alpha=0.85, label=lbl)

    arr = cta.get("arrivals", [])
    if arr:
        ax.scatter(
            [a[2] for a in arr], [a[1] for a in arr], s=22, color="#CC0000", zorder=5, label="Road-sampled reports"
        )
    ax.scatter(
        [FLEET.base_lon], [FLEET.base_lat], s=80, marker="^", color="#000000", zorder=6, label="Depot + Pi Gateway"
    )
    ax.set_xlabel("Longitude (°E)")
    ax.set_ylabel("Latitude (°N)")
    ax.locator_params(axis="x", nbins=4)
    ax.ticklabel_format(axis="x", useOffset=False)
    ax.set_title("Euclidean UAV Flight Chords Over OSM Reports")
    ax.legend(loc="lower left", fontsize=6.5, frameon=True)

    if p_rows:
        ax_p = axes[1]
        cta_p_rows = [
            r
            for r in p_rows
            if r.get("policy", "CTA-Dispatch") == "CTA-Dispatch" or r.get("param_name") == "zero_all_bid"
        ]
        param_labels = {
            ("baseline", "default"): "Default",
            ("w_q", "0.5"): r"$w_q = 0.5$",
            ("w_q", "2.0"): r"$w_q = 2.0$",
            ("w_T", "1.0"): r"$w_T = 1.0$",
            ("w_T", "4.0"): r"$w_T = 4.0$",
            ("w_s", "0.425"): r"$w_s = 0.425$",
            ("w_s", "1.70"): r"$w_s = 1.70$",
            ("t_warn_c", "68.0"): r"$T_{\mathrm{warn}} = 68\,^\circ\mathrm{C}$",
            ("t_warn_c", "76.0"): r"$T_{\mathrm{warn}} = 76\,^\circ\mathrm{C}$",
            ("swap_below_pct", "30.0"): "Swap thresh. = 30%",
            ("swap_below_pct", "45.0"): "Swap thresh. = 45%",
            ("w_q_w_T_w_s", "0.0"): "Queue/thermal/swap wts. = 0",
            ("zero_all_bid", "0.0"): "All bid terms = 0",
        }
        groups: list[tuple[str, float, float]] = []
        seen_keys: list[tuple[str, str]] = []
        for r in cta_p_rows:
            k = (r["param_name"], r["param_val"])
            if k not in seen_keys:
                seen_keys.append(k)
        for pn, pv in seen_keys:
            sub = [r for r in cta_p_rows if r["param_name"] == pn and r["param_val"] == pv]
            lbl = param_labels.get((pn, pv), f"{pn}={pv}")
            groups.append(
                (
                    lbl,
                    float(np.mean([float(x["mean_wait_s"]) for x in sub])),
                    float(np.mean([float(x["battery_swaps"]) for x in sub])),
                )
            )
        y_pos = np.arange(len(groups))
        ax_p.barh(y_pos, [g[1] for g in groups], height=0.62, color="#0072B2", alpha=0.88)
        for yp, g in zip(y_pos, groups, strict=True):
            ax_p.text(g[1] + 2.5, yp, f"{g[1]:.1f} s", va="center", fontsize=6.4)
        ax_p.set_xlim(0, 215)
        ax_p.set_yticks(y_pos)
        ax_p.set_yticklabels([g[0] for g in groups], fontsize=6.6)
        ax_p.invert_yaxis()
        ax_p.set_xlabel("Mean Wait (s)")
        ax_p.set_title("Weight, Threshold & Swap Sensitivity")

    fig.tight_layout()
    return _save(fig, out_dir, "fig6_osm_trajectories")


def main() -> None:
    p = argparse.ArgumentParser(description="Generate IEEE 300 DPI paper figures from runs/paper/ CSV outputs.")
    p.add_argument("--in-dir", type=Path, default=Path("runs/paper"))
    p.add_argument("--out-dir", type=Path, default=Path("runs/paper/figures"))
    p.add_argument("--pi-logs", type=Path, default=Path("runs/pi_logs"))
    p.add_argument("--only-fig1", action="store_true", help="Regenerate only Fig. 1 (system architecture).")
    a = p.parse_args()

    _apply_ieee_style()
    generated: list[Path] = []
    if a.only_fig1:
        res = plot_system_architecture(a.in_dir / "hil_sites_20", a.out_dir)
        if res:
            generated.extend(res)
    else:
        for res in (
            plot_system_architecture(a.in_dir / "hil_sites_20", a.out_dir),
            plot_pi_thermal_characterization(a.pi_logs, a.out_dir, thermal_json=a.in_dir / "thermal_params.json"),
            plot_gateway_trace_comparison(a.in_dir / "trace_snapshot.json", a.out_dir),
            plot_pareto_frontier(
                a.in_dir / "summary_table.csv",
                a.out_dir,
                rho_csv=a.in_dir / "rho_sensitivity.csv",
            ),
            plot_ablation_and_scaleout(
                a.in_dir / "summary_table.csv",
                a.in_dir / "scale_out_results.csv",
                a.out_dir,
                lambda_csv=a.in_dir / "arrival_rate_sweep.csv",
            ),
            plot_osm_trajectories(
                a.in_dir / "trace_snapshot.json",
                a.out_dir,
                param_csv=a.in_dir / "param_sensitivity.csv",
            ),
            plot_live_hil_comparison(
            (a.in_dir / "live_hil_100_c3_cold")
            if (a.in_dir / "live_hil_100_c3_cold").is_dir()
            else (a.in_dir / "live_hil"),
            a.out_dir,
        ),
        ):
            if res:
                generated.extend(res)
    print(f"Generated {len(generated)} figure files in {a.out_dir}:")
    for g in generated:
        print(" -", g.name)


if __name__ == "__main__":
    main()
