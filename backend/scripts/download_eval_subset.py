"""Download Hai's aerial test subset (769 imgs), val_sample (100 imgs), and clean HighRPD tiles from Google Drive."""

from __future__ import annotations

import csv
import json
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

GDRIVE = shutil.which("gdrive") or "gdrive"

ROOT = Path(__file__).resolve().parents[1]
EVAL_DIR = ROOT / "data" / "eval"
MANIFEST_CACHE = EVAL_DIR / "meta" / "drive_manifests.json"

FOLDERS = {
    "test_images": "1R6JtPPuI0GLejn-J__7bj0FntZ_pnpK4",
    "test_labels": "19OBW3gyJ-53NMvA8FMbMYDSeh8OUqyMN",
    "val_images": "1q4C00luN0y72YY2NfX1N1jDP5BNbJEiQ",
    "val_labels": "1C9-y7erhDpPi2R-zmSupEpq0O_aXp5UR",
    "highrpd_images": "1VsoMw64zlHVSYyvDazolkuH7AVtM2aZJ",
    "highrpd_labels": "1zCLrA9S4PrPOjN7LN5UC3bCM_J_d-_Sl",
}


def gdrive_ls(folder_id: str, retries: int = 3) -> list[dict]:
    last_err = ""
    for attempt in range(1, retries + 1):
        proc = subprocess.run(
            [GDRIVE, "readonly", "ls", folder_id, "--max", "0", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout)
            return data if isinstance(data, list) else data.get("files", data.get("items", []))
        last_err = (proc.stderr or proc.stdout or "").strip()
        print(f"  [retry {attempt}/{retries}] gdrive ls {folder_id} failed: {last_err[:200]}", flush=True)
        time.sleep(2.0 * attempt)
    raise RuntimeError(f"gdrive ls {folder_id} failed after {retries} attempts: {last_err}")


def gdrive_download(file_id: str, out_path: Path, retries: int = 3) -> bool:
    if out_path.is_file() and out_path.stat().st_size > 0:
        return True
    out_path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, retries + 1):
        proc = subprocess.run(
            [GDRIVE, "readonly", "download", file_id, "--out", str(out_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode == 0 and out_path.is_file():
            return True
        time.sleep(0.5 * attempt)
    return False


def download_batch(pairs: list[tuple[str, Path]], label: str, workers: int = 6) -> tuple[int, int]:
    ok = fail = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(gdrive_download, fid, dst): dst for fid, dst in pairs}
        for idx, fut in enumerate(as_completed(futs), 1):
            if fut.result():
                ok += 1
            else:
                fail += 1
            if idx % 100 == 0 or idx == len(pairs):
                print(f"[{label}] {idx}/{len(pairs)} (ok={ok}, fail={fail})", flush=True)
    return ok, fail


def main() -> None:
    # 1. Determine the exact 769 aerial test filenames from Hai's image_info.csv.
    aerial_imgs: set[str] = set()
    with (EVAL_DIR / "test" / "image_info.csv").open(encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if row["view"] == "aerial":
                aerial_imgs.add(row["image"])
    aerial_stems = {Path(name).stem for name in aerial_imgs}
    print(f"Target aerial test images: {len(aerial_imgs)}", flush=True)

    # 2. Fetch full Drive manifests (--max 0), with local cache so retries never re-list finished folders.
    manifests: dict[str, list[dict]] = {}
    if MANIFEST_CACHE.is_file():
        manifests = json.loads(MANIFEST_CACHE.read_text(encoding="utf-8"))
    MANIFEST_CACHE.parent.mkdir(parents=True, exist_ok=True)
    for k, fid in FOLDERS.items():
        if k not in manifests or not manifests[k]:
            print(f"Listing Drive folder {k} ({fid})...", flush=True)
            manifests[k] = gdrive_ls(fid)
            MANIFEST_CACHE.write_text(json.dumps(manifests), encoding="utf-8")
        print(f"  {k}: {len(manifests[k])} files", flush=True)

    # 3. Download all 100 val_sample images + labels (skip HTTP download for 0-byte empty labels).
    val_img_pairs = [(f["id"], EVAL_DIR / "val_sample" / "images" / f["name"]) for f in manifests["val_images"]]
    val_lbl_pairs: list[tuple[str, Path]] = []
    for f in manifests["val_labels"]:
        dst = EVAL_DIR / "val_sample" / "labels" / f["name"]
        if int(f.get("size", 0) or 0) == 0:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text("", encoding="utf-8")
        else:
            val_lbl_pairs.append((f["id"], dst))
    download_batch(val_img_pairs + val_lbl_pairs, "val_sample")

    # 4. Download all 769 aerial test images + matching non-empty labels.
    t_img_pairs = [
        (f["id"], EVAL_DIR / "aerial_test" / "images" / f["name"])
        for f in manifests["test_images"]
        if f["name"] in aerial_imgs
    ]
    t_lbl_pairs: list[tuple[str, Path]] = []
    for f in manifests["test_labels"]:
        if Path(f["name"]).stem in aerial_stems:
            dst = EVAL_DIR / "aerial_test" / "labels" / f["name"]
            if int(f.get("size", 0) or 0) == 0:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text("", encoding="utf-8")
            else:
                t_lbl_pairs.append((f["id"], dst))
    download_batch(t_img_pairs + t_lbl_pairs, "aerial_test")

    # Write aerial_test/data.yaml so Ultralytics model.val() can evaluate directly on the 769 aerial test subset.
    yaml_text = (
        f"path: {(EVAL_DIR / 'aerial_test').as_posix()}\n"
        "train: images\n"
        "val: images\n"
        "test: images\n"
        "names:\n"
        "  0: D00\n"
        "  1: D10\n"
        "  2: D20\n"
        "  3: D40\n"
    )
    (EVAL_DIR / "aerial_test" / "data.yaml").write_text(yaml_text, encoding="utf-8")

    # 5. Download 200 clean (0-byte label) external_highrpd aerial drone tiles for clean-road FP measurement.
    clean_stems = sorted(
        Path(f["name"]).stem for f in manifests["highrpd_labels"] if int(f.get("size", 0) or 0) == 0
    )[:200]
    clean_stem_set = set(clean_stems)
    hr_img_pairs = [
        (f["id"], EVAL_DIR / "highrpd_clean" / "images" / f["name"])
        for f in manifests["highrpd_images"]
        if Path(f["name"]).stem in clean_stem_set
    ]
    hr_lbl_dir = EVAL_DIR / "highrpd_clean" / "labels"
    hr_lbl_dir.mkdir(parents=True, exist_ok=True)
    for stem in clean_stems:
        (hr_lbl_dir / f"{stem}.txt").write_text("", encoding="utf-8")
    download_batch(hr_img_pairs, "highrpd_clean")

    print("All aerial evaluation downloads complete!", flush=True)


if __name__ == "__main__":
    main()
