#!/usr/bin/env python3
"""Distil the weapon detector into a nano model for CPU / edge boxes (teacher pseudo-labels).

Teacher: the YOLOv8s-P2 weapon model (E4). Student: YOLOv8n-P2 (training/models/yolov8n-p2-weapon.yaml).
Response-based distillation, Ultralytics-compatible: the teacher labels every training image and
any extra unlabelled camera frames; its confident boxes that no ground-truth box already covers
are added as labels. The student then trains on that dataset with the normal trainer. This is the
"pseudo-label" form of knowledge distillation (no feature imitation: Ultralytics' trainer has no
hook for a teacher's logits), and it is what lets the student learn from frames nobody labelled.

    python -m training.distill_detector build --teacher runs/experiments/E4/seed13/.../best.pt \\
        --data datasets/exp/E3 --unlabelled data/eval/calib_frames --out datasets/exp/E3_distil
    python -m training.train_detector --data datasets/exp/E3_distil --config training/configs/weapon_v2.yaml \\
        --set arch=yolov8n-p2-weapon.yaml --set weights=yolov8n.pt --set imgsz=960 --seed 13
    # baseline: the same student on datasets/exp/E3 (no teacher); compare all three with
    python -m training.eval_detector --model <student or teacher best.pt> --data datasets/exp/E3 --json ...

val/ and test/ are copied unchanged: the teacher never touches the images the student is scored on.
"""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

import numpy as np

IMG_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


def iou(a, b) -> float:
    iw = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    ih = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = iw * ih
    u = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / u if u > 0 else 0.0


def merge_labels(gt: List[Tuple[int, float, float, float, float]], teacher: List[Tuple[int, float, float, float, float, float]],
                 conf: float, max_iou: float = 0.5) -> List[Tuple[int, float, float, float, float]]:
    """YOLO-normalised (cls, cx, cy, w, h) ground truth + teacher boxes (…, score) that clear `conf`
    and overlap no ground-truth box by `max_iou` or more."""
    def corners(b):
        return (b[1] - b[3] / 2, b[2] - b[4] / 2, b[1] + b[3] / 2, b[2] + b[4] / 2)
    out = list(gt)
    for t in teacher:
        if t[5] < conf:
            continue
        if all(iou(corners(t), corners(g)) < max_iou for g in out):
            out.append(tuple(t[:5]))
    return out


def read_yolo(path: Path) -> List[tuple]:
    rows = []
    for line in path.read_text().splitlines() if path.is_file() else []:
        p = line.split()
        if len(p) == 5:
            rows.append((int(float(p[0])), *map(float, p[1:])))
    return rows


def teacher_boxes(model, img_path: Path, imgsz: int) -> List[tuple]:
    r = model(str(img_path), conf=0.05, imgsz=imgsz, verbose=False)[0]
    out = []
    for (cx, cy, w, h), c, k in zip(r.boxes.xywhn.cpu().numpy(), r.boxes.conf.cpu().numpy(), r.boxes.cls.cpu().numpy()):
        out.append((int(k), float(cx), float(cy), float(w), float(h), float(c)))
    return out


def build(teacher: str, data: Path, out: Path, unlabelled: Optional[Path], conf: float, imgsz: int) -> dict:
    from ultralytics import YOLO

    from training.models import register_custom_modules
    register_custom_modules()
    model = YOLO(teacher)
    if out.exists():
        shutil.rmtree(out)
    stats = {"train_images": 0, "gt_boxes": 0, "teacher_boxes_added": 0, "unlabelled_images": 0}
    for split in ("val", "test"):
        for kind in ("images", "labels"):
            if (data / kind / split).is_dir():
                shutil.copytree(data / kind / split, out / kind / split)
    (out / "images" / "train").mkdir(parents=True, exist_ok=True)
    (out / "labels" / "train").mkdir(parents=True, exist_ok=True)
    for img in sorted(p for p in (data / "images" / "train").iterdir() if p.suffix.lower() in IMG_EXT):
        gt = read_yolo(data / "labels" / "train" / f"{img.stem}.txt")
        merged = merge_labels(gt, teacher_boxes(model, img, imgsz), conf)
        shutil.copy2(img, out / "images" / "train" / img.name)
        _write(out / "labels" / "train" / f"{img.stem}.txt", merged)
        stats["train_images"] += 1
        stats["gt_boxes"] += len(gt)
        stats["teacher_boxes_added"] += len(merged) - len(gt)
    if unlabelled and unlabelled.is_dir():
        for img in sorted(p for p in unlabelled.rglob("*") if p.suffix.lower() in IMG_EXT):
            name = f"unl__{img.stem}{img.suffix}"
            boxes = merge_labels([], teacher_boxes(model, img, imgsz), conf)
            shutil.copy2(img, out / "images" / "train" / name)
            _write(out / "labels" / "train" / f"unl__{img.stem}.txt", boxes)
            stats["unlabelled_images"] += 1
            stats["teacher_boxes_added"] += len(boxes)
    yaml_src = (data / "data.yaml").read_text()
    (out / "data.yaml").write_text("\n".join(
        f"path: {out.resolve()}" if line.startswith("path:") else line for line in yaml_src.splitlines()) + "\n")
    return stats


def _write(path: Path, rows) -> None:
    path.write_text("".join(f"{int(r[0])} {r[1]:.6f} {r[2]:.6f} {r[3]:.6f} {r[4]:.6f}\n" for r in rows))


def main(argv: Optional[Sequence[str]] = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--teacher", required=True)
    b.add_argument("--data", required=True, help="YOLO dataset (images/{train,val,test}, labels/, data.yaml)")
    b.add_argument("--out", required=True)
    b.add_argument("--unlabelled", help="extra camera frames, no labels (the teacher labels them)")
    b.add_argument("--conf", type=float, default=0.6, help="teacher score a pseudo-label needs")
    b.add_argument("--imgsz", type=int, default=960)
    args = ap.parse_args(argv)
    stats = build(args.teacher, Path(args.data), Path(args.out), Path(args.unlabelled) if args.unlabelled else None,
                  args.conf, args.imgsz)
    print(stats)
    return stats


if __name__ == "__main__":
    np.seterr(all="ignore")
    main()
