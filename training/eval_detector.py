#!/usr/bin/env python3
"""Score a weapon detector on the held-out test split: mAP, recall by object size, false alarms, speed.

    # a trained model, whole frame (the way `weapon.mode: full` runs)
    python -m training.eval_detector --model runs/experiments/E4/seed13/.../best.pt --data datasets/weapons_v2

    # inference strategies on the same model (E6)
    python -m training.eval_detector --model best.pt --data datasets/weapons_v2 --mode tiles --tiles 2
    python -m training.eval_detector --model best.pt --data datasets/weapons_v2 --mode person_crop
    python -m training.eval_detector --model best.pt --data datasets/weapons_v2 --mode both

    # B1: zero-shot YOLO-World with text prompts, no training at all
    python -m training.eval_detector --zero-shot yolov8s-worldv2.pt --data datasets/weapons_v2

Every model's class names are mapped to the 3 kinds (blade / firearm / blunt): a 10-class BD model
(E1) and a gun/knife model trained on a public set (B2) are then scored on exactly the same boxes.
Names that are not weapons ("person", "phone") are dropped.

`--subset own` scores only frames of our own CCTV sessions (the number that matters for deployment);
`--subset real` only the photos. Results: JSON with mAP50, mAP50-95, per-class AP, class-agnostic AP,
recall per size bin at `--conf`, precision / recall / weapon-free-image false alarm rate at `--conf`,
and ms per frame.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np

from training.detection_metrics import evaluate

KINDS = ["blade", "firearm", "blunt"]
IMG_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
MODES = ("full", "tiles", "person_crop", "both")

# B1 prompts. Several prompts per kind: YOLO-World matches text, and "ramda" means nothing to it.
ZERO_SHOT_PROMPTS = {
    "blade": ["knife", "machete", "sword", "sickle", "cleaver", "dagger"],
    "firearm": ["gun", "pistol", "rifle", "handgun"],
    "blunt": ["metal rod", "wooden stick", "baseball bat", "iron pipe"],
}


def kind_index(name: str):
    from training.weapon_classes import kind_of
    return kind_of(name)


def file_hashes(folders) -> set:
    """MD5 of every image in these folders (recursively): the same picture under another name."""
    import hashlib
    out = set()
    for f in folders:
        for img in Path(f).rglob("*"):
            if img.is_file() and img.suffix.lower() in IMG_EXT:
                out.add(hashlib.md5(img.read_bytes()).hexdigest())
    return out


def drop_seen(items, seen: set):
    """Items whose image is not one the model trained on: (kept, dropped count)."""
    import hashlib
    kept = [it for it in items if hashlib.md5(Path(it[0]).read_bytes()).hexdigest() not in seen]
    return kept, len(items) - len(kept)


def load_split(data: Path, split: str = "test", subset: str = "all"):
    """[(image path, [(kind, x1, y1, x2, y2)])] of one split, labels mapped to the 3 kinds."""
    import cv2
    import yaml
    names = (yaml.safe_load((data / "data.yaml").read_text()) or {}).get("names") or {}
    names = dict(enumerate(names)) if isinstance(names, list) else {int(k): v for k, v in names.items()}
    to_kind = {i: kind_index(n) for i, n in names.items()}
    folder = data / "images" / split
    if not folder.is_dir():
        raise SystemExit(f"no {folder}: build the dataset with a {split} split first")
    out = []
    for img in sorted(p for p in folder.iterdir() if p.suffix.lower() in IMG_EXT):
        if subset == "own" and not img.stem.startswith("own_"):
            continue
        if subset == "real" and not img.stem.startswith("real__"):
            continue
        if subset == "neg" and not img.stem.startswith("neg__"):
            continue
        h, w = cv2.imread(str(img)).shape[:2]
        lbl = data / "labels" / split / f"{img.stem}.txt"
        gts = []
        for line in lbl.read_text().splitlines() if lbl.is_file() else []:
            p = line.split()
            if len(p) != 5:
                continue
            k = to_kind.get(int(float(p[0])))
            if k is None:
                continue
            cx, cy, bw, bh = (float(v) for v in p[1:])
            gts.append((KINDS[k], (cx - bw / 2) * w, (cy - bh / 2) * h, (cx + bw / 2) * w, (cy + bh / 2) * h))
        out.append((img, gts))
    return out


class Predictor:
    """Boxes with a kind for one image, the way one inference strategy produces them."""

    def __init__(self, model_path: str = "", zero_shot: str = "", mode: str = "full", tiles: int = 2,
                 imgsz: int = 0, min_conf: float = 0.001, device: str = "cpu",
                 person_model: str = "yolov8s.pt", prompts: dict = None):
        from core.detectors.weapon_detector import WeaponDetector
        if mode not in MODES:
            raise SystemExit(f"--mode must be one of {MODES}")
        self.mode, self.tiles, self.device = mode, tiles, device
        if zero_shot:
            from ultralytics import YOLOWorld
            model = YOLOWorld(zero_shot)
            prompts = prompts or ZERO_SHOT_PROMPTS
            texts = [t for kind in KINDS for t in prompts.get(kind, [])]
            model.set_classes(texts)
            self.kind_of = {i: KINDS.index(next(k for k in KINDS if t in prompts.get(k, []))) for i, t in enumerate(texts)}
        else:
            from ultralytics import YOLO
            from training.models import register_custom_modules
            register_custom_modules()
            model = YOLO(model_path)
            self.kind_of = {i: kind_index(n) for i, n in (model.names or {}).items()}
        if imgsz:
            model.overrides["imgsz"] = imgsz
        self.model = model
        wd_mode = "full" if mode in ("full", "tiles") else mode
        self.det = WeaponDetector("", min_conf, device, mode=wd_mode, model=model)
        self.det.names = dict(model.names or {})
        self.people = None
        if mode in ("person_crop", "both"):
            from ultralytics import YOLO
            self.people = YOLO(person_model)

    def _tiles(self, frame):
        """Full frame + n x n overlapping tiles (SAHI-style slicing), merged by NMS. Unlike
        `weapon.tiles` in the pipeline it runs at any resolution, so it can be compared on all frames."""
        from core.detectors.device import read_boxes
        from core.detectors.weapon_detector import merge, tile_regions, to_frame
        h, w = frame.shape[:2]
        looks = [(0, 0, w, h)] + tile_regions(frame.shape, self.tiles)
        results = self.model([frame[r[1]:r[3], r[0]:r[2]] for r in looks], conf=self.det.conf_threshold,
                             verbose=False, device=self.device)
        dets = []
        for r, boxes in zip(looks, [read_boxes([x]) for x in results]):
            for x1, y1, x2, y2, conf, cls in boxes:
                dets.append({"bbox": to_frame((x1, y1, x2, y2), r, 1.0), "score": conf, "class_id": cls})
        return merge(dets)

    def __call__(self, frame):
        if self.mode == "tiles":
            dets = self._tiles(frame)
        else:
            people = None
            if self.people is not None:
                r = self.people.predict(frame, conf=0.4, classes=[0], verbose=False, device=self.device)[0]
                people = [([*map(int, b)], float(c), 0) for b, c in zip(r.boxes.xyxy.tolist(), r.boxes.conf.tolist())]
            dets = self.det.detect(frame, people=people)
        out = []
        for d in dets:
            k = self.kind_of.get(int(d["class_id"]))
            if k is not None:
                out.append((KINDS[k], float(d["score"]), *map(float, d["bbox"])))
        return out


def run(predictor: Predictor, items, conf: float, warmup: int = 2) -> dict:
    import cv2
    gts, preds, times = {}, {}, []
    for i, (path, g) in enumerate(items):
        frame = cv2.imread(str(path))
        t0 = time.perf_counter()
        p = predictor(frame)
        if i >= warmup:
            times.append(time.perf_counter() - t0)
        gts[path.name] = g
        preds[path.name] = p
    res = evaluate(gts, preds, KINDS, conf=conf)
    res["ms_per_frame"] = float(np.mean(times) * 1000) if times else None
    return res


def main(argv=None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--model", default="", help="trained .pt")
    ap.add_argument("--zero-shot", default="", help="YOLO-World weights for B1, e.g. yolov8s-worldv2.pt")
    ap.add_argument("--data", required=True, help="YOLO dataset folder with data.yaml")
    ap.add_argument("--split", default="test")
    ap.add_argument("--subset", default="all", choices=["all", "own", "real", "neg"])
    ap.add_argument("--mode", default="full", choices=MODES)
    ap.add_argument("--tiles", type=int, default=2)
    ap.add_argument("--imgsz", type=int, default=0, help="0 = the size the model was trained at")
    ap.add_argument("--conf", type=float, default=0.4, help="deployment threshold for recall / false alarms")
    ap.add_argument("--device", default="cpu")
    ap.add_argument("--person-model", default="yolov8s.pt")
    ap.add_argument("--json", default="", help="write the result here")
    ap.add_argument("--exclude-train", nargs="*", default=[],
                    help="image folders the model was trained on (e.g. datasets/weapons_all/images): test images "
                         "found there, by content, are left out. A model scored on its own training images "
                         "reports memory (the deployed weapon model: mAP50 0.85 on them, 0.02 without)")
    args = ap.parse_args(argv)
    if bool(args.model) == bool(args.zero_shot):
        raise SystemExit("give exactly one of --model or --zero-shot")
    items = load_split(Path(args.data), args.split, args.subset)
    dropped = 0
    if args.exclude_train:
        items, dropped = drop_seen(items, file_hashes(args.exclude_train))
        print(f"left out {dropped} test images the model trained on")
    if not items:
        raise SystemExit("no images to score")
    pred = Predictor(args.model, args.zero_shot, args.mode, args.tiles, args.imgsz, 0.001, args.device, args.person_model)
    res = run(pred, items, args.conf)
    res.update({"model": args.model or args.zero_shot, "mode": args.mode, "data": args.data, "split": args.split,
                "subset": args.subset, "left_out_seen": dropped, "tiles": args.tiles if args.mode == "tiles" else None, "imgsz": args.imgsz or None})
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(res, indent=2))
    show = {k: res[k] for k in ("mAP50", "mAP50_95", "agnostic_AP50", "ms_per_frame")}
    print(json.dumps(show, indent=2))
    print("recall by size:", json.dumps({k: v["recall"] for k, v in res["recall_by_size"].items()}))
    print("at conf:", json.dumps(res["at_conf"]))
    return res


if __name__ == "__main__":
    main()
