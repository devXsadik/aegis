#!/usr/bin/env python3
"""Record training frames for the weapon model from your own camera.

The deployed model learnt from ~136 close-up photos and calls a torso "ramda" on this webcam. What
fixes that is frames from THIS camera: people holding real weapons (positives) and the same scene
without them (negatives), labelled, then a retrain (training/build_weapon_dataset.py).

    # 1. hold a weapon, move around, near and far; one session per weapon / person / lighting
    python scripts/capture_weapon_frames.py --label positive --name churi_day1 --count 150
    # 2. the same room, nobody armed (phones, bottles, hands empty)
    python scripts/capture_weapon_frames.py --label negative --name room_day1 --count 100
    # 3. a recorded clip instead of the live camera
    python scripts/capture_weapon_frames.py --source clip.mp4 --label positive --name clip1

Frames go to datasets/weapons_own/<session>/images + labels (YOLO, classes blade / firearm / blunt).
Positives are PRE-LABELLED by the current weapon model and COCO knife at a low threshold, listed in
<session>/needs_check.txt: open the session in a labelling tool (Label Studio, CVAT, labelImg in
YOLO mode), fix or draw every box, then delete needs_check.txt. Negatives get empty label files.

Stop the pipeline first (the camera can be open in one program only). Press Ctrl-C to stop early.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cv2  # noqa: E402

CLASSES = ["blade", "firearm", "blunt"]                    # training/configs/weapon_cctv.yaml order
KIND_ID = {"blade": 0, "firearm": 1, "blunt": 2}


def class_of(name: str) -> int | None:
    """Weapon model / COCO class name → 3-class id (unknown names → None)."""
    from utils.alerts.notification_hub import WEAPON_KIND
    kind = WEAPON_KIND.get(str(name).lower())
    return KIND_ID.get(kind) if kind else None


def yolo_line(cls: int, box, w: int, h: int) -> str:
    x1, y1, x2, y2 = (float(v) for v in box)
    x1, x2 = max(0.0, min(x1, x2)), min(float(w), max(x1, x2))
    y1, y2 = max(0.0, min(y1, y2)), min(float(h), max(y1, y2))
    return f"{cls} {(x1 + x2) / 2 / w:.6f} {(y1 + y2) / 2 / h:.6f} {(x2 - x1) / w:.6f} {(y2 - y1) / h:.6f}"


def open_source(source: str):
    """device:<uid> | camera index | video file → cv2.VideoCapture."""
    if source.startswith("device:"):
        from utils.media.devices import device_index
        return cv2.VideoCapture(device_index(source.split(":", 1)[1]))
    if source.isdigit():
        return cv2.VideoCapture(int(source))
    return cv2.VideoCapture(source)


def default_source() -> str:
    """The laptop camera from config/cameras.yaml, else index 0."""
    import yaml
    try:
        cams = (yaml.safe_load((ROOT / "config" / "cameras.yaml").read_text()) or {}).get("cameras") or []
        for c in cams:
            src = str(c.get("source", ""))
            if src.startswith("device:") or src.isdigit():
                return src
    except OSError:
        pass
    return "0"


class PreLabeller:
    """Current weapon model + COCO knife at a low threshold: boxes to correct, not to trust."""

    def __init__(self, conf: float = 0.25):
        from core.detectors.detector import HumanDetector
        from core.detectors.weapon_detector import WeaponDetector, merge
        self.merge = merge
        self.people = HumanDetector(str(ROOT / "models" / "yolov8s.pt"), 0.5, "cpu")
        wpath = ROOT / "models" / "weapon_yolo.pt"
        self.weapons = WeaponDetector(str(wpath), conf, "cpu", mode="full") if wpath.exists() else None
        self.conf = conf

    def __call__(self, frame) -> list:
        people, _, _, knives = self.people.detect_all(frame, vehicles=False, knife_conf=self.conf)
        dets = list(knives) + (self.weapons.detect(frame) if self.weapons else [])
        return [(class_of(d["class_name"]), d["bbox"]) for d in self.merge(dets) if class_of(d["class_name"]) is not None]


def capture(args) -> dict:
    session = re.sub(r"[^A-Za-z0-9_-]+", "_", args.name).strip("_") or time.strftime("s%Y%m%d_%H%M%S")
    base = Path(args.out) / session
    (base / "images").mkdir(parents=True, exist_ok=True)
    (base / "labels").mkdir(parents=True, exist_ok=True)
    cap = open_source(args.source or default_source())
    if not cap.isOpened():
        raise SystemExit("Could not open the camera / video (is the pipeline still using it?)")
    pre = PreLabeller(args.prelabel_conf) if args.label == "positive" and not args.no_prelabel else None
    is_file = Path(str(args.source or "")).is_file()
    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    saved, boxes, check, last, n = 0, 0, [], 0.0, 0
    print(f"Recording {args.label} frames into {base} (every {args.every}s, up to {args.count}). Ctrl-C to stop.")
    try:
        while saved < args.count:
            ok, frame = cap.read()
            if not ok:
                break
            n += 1
            now = n / fps if is_file else time.time()
            if now - last < args.every:
                continue
            last = now
            name = f"{session}_{saved:05d}"
            h, w = frame.shape[:2]
            lines = []
            if pre is not None:
                lines = [yolo_line(c, b, w, h) for c, b in pre(frame)]
                check.append(name)
            cv2.imwrite(str(base / "images" / f"{name}.jpg"), frame, [cv2.IMWRITE_JPEG_QUALITY, 92])
            (base / "labels" / f"{name}.txt").write_text("\n".join(lines) + ("\n" if lines else ""))
            saved += 1
            boxes += len(lines)
            if saved % 10 == 0:
                print(f"  {saved} frames, {boxes} pre-labelled boxes")
    except KeyboardInterrupt:
        pass
    finally:
        cap.release()
    if check:
        (base / "needs_check.txt").write_text("\n".join(check) + "\n")
    meta = {"session": session, "label": args.label, "frames": saved, "prelabelled_boxes": boxes,
            "classes": CLASSES, "source": args.source or default_source(), "created": time.strftime("%Y-%m-%d %H:%M")}
    (base / "session.json").write_text(json.dumps(meta, indent=2))
    print(f"Saved {saved} frames to {base}" + (f"; check every box listed in {base / 'needs_check.txt'}" if check else ""))
    return meta


def main(argv=None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--label", choices=("positive", "negative"), required=True,
                    help="positive: someone holds a weapon in every frame; negative: no weapon anywhere")
    ap.add_argument("--name", default="", help="session name (one per weapon / person / lighting)")
    ap.add_argument("--source", default="", help="device:<uid>, camera index or video file (default: the laptop camera)")
    ap.add_argument("--count", type=int, default=150)
    ap.add_argument("--every", type=float, default=0.7, help="seconds between saved frames (move between them)")
    ap.add_argument("--out", default=str(ROOT / "datasets" / "weapons_own"))
    ap.add_argument("--prelabel-conf", type=float, default=0.25)
    ap.add_argument("--no-prelabel", action="store_true")
    return capture(ap.parse_args(argv))


if __name__ == "__main__":
    main()
