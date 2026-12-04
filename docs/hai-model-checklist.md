# Model Handoff Checklist for Hai (Pothole Detector for Paper & Pi HIL)

Everything needed from Hai so we can export to NCNN (`320 px` & `640 px`), benchmark on the Raspberry Pi 3 Model B V1.2, calibrate real accuracy vs. speed trade-offs, and cite exact ML methodology in the conference paper.

## 1. Required Files

| Priority | Item | Where It Goes in Repo | Why It Is Needed |
|---|---|---|---|
| **Must have** | Trained FP32 weights (`best.pt`) | `backend/weights/pothole_best.pt` | Export to `320 px` & `640 px` NCNN (and test INT8 calibration) for the Raspberry Pi 3B V1.2. |
| **Must have** | Frozen **test split** images + YOLO `.txt` labels (prefer aerial / UAV view, ideally 150–500+ images including both **pothole/defect** images AND **clean-road negative** images with empty `.txt` labels) | `backend/data/eval/images/test/` and `backend/data/eval/labels/test/` | Required to compute real `320 px` vs `640 px` mAP50, recall, precision, false-positive rate, and multi-frame early-exit curves (`run/eval_edge_accuracy.py`). |
| **Must have** | Matching YOLO `data.yaml` (with exact class index mapping, e.g., `0: D00, 1: D10, 2: D20, 3: D40`) | `backend/data/eval/data.yaml` | Required by `model.val(...)` and NCNN metadata export (`metadata.yaml`). |
| **Helpful** | 50–100 **validation** images (aerial + ground) for INT8 calibration | `backend/data/eval/images/val/` | Lets us test whether Ultralytics NCNN INT8 calibration (`data=...`) cuts Pi 3B latency further with `<= 0.01` mAP drop. |
| **Helpful** | 10–20 real **aerial pothole survey frames** (especially sequential frames of the same road segment if available) | `backend/data/eval/aerial_hil_frames/` | Replayed over LAN from PC to Pi 3B during Stage 5 live HIL experiments instead of the 4 mock street photos. |

## 2. Exact Metadata Needed for the Paper's Experimental Setup Section

Ask Hai for these exact facts (1 short message is enough):

1. **Base architecture & Ultralytics version:** e.g., `yolov8n` / `yolo11n`, exact `imgsz` used during training (e.g., `640`), parameter count / GFLOPs.
2. **Dataset provenance & split counts:** Exact public dataset name(s) + citation/URL (e.g., RDD2022 + Roboflow/Kaggle UAV pothole set), total images before/after deduplication, exact train / val / test counts, and **ground vs. aerial image breakdown**.
3. **Class schema & tuned thresholds:** Exact classes trained (`D00/D10/D20/D40` or binary `pothole`) and validation-tuned confidence / IoU thresholds (`config.INFER.conf_thresholds`).
4. **Training recipe:** Epochs, batch size, optimizer, augmentations, GPU model used (e.g., T4 / RTX 3090 / A100), and final **FP32 test-set metrics** (`mAP50`, `mAP50-95`, per-class AP, Precision, Recall) so our NCNN `640` & `320` accuracy-drop table matches Hai's FP32 baseline identically.

## 3. One-Command Verification Once Files Arrive

Drop the files into the paths above and run from `backend/`:

```powershell
# Export 320 & 640 NCNN + measure real mAP50/mAP50-95 & early-exit calibration JSON:
.\.venv\Scripts\python.exe -m run.eval_edge_accuracy `
  --weights weights\pothole_best.pt `
  --data-yaml data\eval\data.yaml `
  --test-images data\eval\images\test `
  --test-labels data\eval\labels\test `
  --out-dir runs\paper
```
